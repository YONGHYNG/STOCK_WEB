import unittest
import sqlite3
import tempfile
from pathlib import Path
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pandas as pd

from backend.strategy.entry_timing import (
    BAR_MS, ENTRY_TIMING_LOOKBACK_BARS, assess_entry_timing,
    timing_entry_check, scheduled_timing_check,
)


def frame_for(side="LONG", structural=False):
    rows = [dict(timestamp=1_800_000_000_000 + i * BAR_MS,
                 open=100., high=103., low=98., close=102., atr14=10.,
                 ema20=100., vwap=99.) for i in range(90)]
    if structural:
        rows[-3].update(open=102., high=107., low=101., close=106.)
        rows[-2].update(open=106., high=105., low=103., close=104.)
        rows[-1].update(open=104., high=108., low=104., close=107.)
    else:
        rows[-3].update(open=102., high=106., low=102., close=105.)
        rows[-2].update(open=105., high=103., low=100., close=101.)
        rows[-1].update(open=101., high=105., low=101., close=104.)
    # Keep OHLC internally consistent, including pullback candle opens.
    rows[-2]["open"] = rows[-2]["high"]
    df = pd.DataFrame(rows)
    if side == "SHORT":
        high, low = df.high.copy(), df.low.copy()
        for key in ("open", "close", "ema20", "vwap"):
            df[key] = 200 - df[key]
        df["high"], df["low"] = 200 - low, 200 - high
    return df


class EntryTimingTests(unittest.TestCase):
    def test_continuous_analysis_keeps_one_sample_per_candle_for_24_hours(self):
        from api.services import trading_control_service as svc

        samples = []
        first = {"timestamp": 1000, "direction": "LONG"}
        recalculated = {"timestamp": 1000, "direction": "SHORT"}
        svc._append_analysis_sample(samples, first, 2)
        svc._append_analysis_sample(samples, recalculated, 2)
        svc._append_analysis_sample(samples, {"timestamp": 2000}, 2)
        svc._append_analysis_sample(samples, {"timestamp": 3000}, 2)

        self.assertEqual([item["timestamp"] for item in samples], [2000, 3000])
        self.assertNotIn(first, samples)

    def test_new_session_inherits_all_time_analysis_without_using_it_as_session_event(self):
        from api.services import trading_control_service as svc

        prior = [{
            "timestamp": 1000,
            "direction": "SHORT",
            "long_probability": 20,
            "short_probability": 80,
            "timeframe_directions": {"5m": "SHORT", "15m": "SHORT", "1H": "SHORT"},
        }]
        with patch.object(svc, "_continuous_analysis_samples", prior):
            run = svc._new_scheduled_analysis_run()

        self.assertEqual(run["score_samples"], prior)
        self.assertIsNot(run["score_samples"], prior)
        self.assertEqual(run["samples"], [])

    def test_scale_in_price_must_strictly_improve_the_current_average(self):
        from backend.order.paper_trader import PaperTrader, is_better_scale_in_price

        self.assertTrue(is_better_scale_in_price("LONG", 99, 100))
        self.assertFalse(is_better_scale_in_price("LONG", 100, 100))
        self.assertFalse(is_better_scale_in_price("LONG", 101, 100))
        self.assertTrue(is_better_scale_in_price("SHORT", 101, 100))
        self.assertFalse(is_better_scale_in_price("SHORT", 100, 100))
        self.assertFalse(is_better_scale_in_price("SHORT", 99, 100))

        trader = PaperTrader()
        trader._open_id = 77
        trader._open_data = {"direction": "LONG", "entry": 100.0, "size": 1.0}
        with self.assertRaises(ValueError):
            trader.scale_in(100.0, 0.5, {})

    def test_entry_timing_uses_sixty_completed_five_minute_bars(self):
        frame = frame_for()
        self.assertEqual(ENTRY_TIMING_LOOKBACK_BARS, 60)
        self.assertFalse(
            assess_entry_timing(frame.iloc[-59:], "LONG", {})["confirmed"]
        )
        self.assertTrue(
            assess_entry_timing(frame.iloc[-60:], "LONG", {})["confirmed"]
        )

    def test_touch_alone_does_not_confirm_but_restart_does_both_sides(self):
        for side in ("LONG", "SHORT"):
            frame = frame_for(side)
            self.assertFalse(assess_entry_timing(frame.iloc[:-1], side, {})["confirmed"])
            result = assess_entry_timing(frame, side, {})
            self.assertTrue(result["confirmed"], result)
            self.assertEqual(result["kind"], "PULLBACK_CONFIRMATION")

    def test_countertrend_requires_break_then_separate_retest(self):
        for side, other in (("LONG", "SHORT"), ("SHORT", "LONG")):
            self.assertFalse(assess_entry_timing(frame_for(side), side, {"30m": other})["confirmed"])
            frame = frame_for(side, True)
            result = assess_entry_timing(frame, side, {"30m": other, "1H": other})
            self.assertTrue(result["confirmed"], result)
            self.assertEqual(result["kind"], "STRUCTURE_RETEST")
            self.assertFalse(assess_entry_timing(frame.iloc[:-2], side, {"1H": other})["confirmed"])

    def test_no_chasing_after_confirmation_or_structure_failure(self):
        for side, sign in (("LONG", 1), ("SHORT", -1)):
            result = assess_entry_timing(frame_for(side), side, {})
            price = result["confirmation_price"]
            now = result["timestamp"] + BAR_MS + 1000
            self.assertTrue(timing_entry_check(result, price, now)[0])
            self.assertFalse(timing_entry_check(result, price + sign * 3, now)[0])
            self.assertFalse(timing_entry_check(result, result["invalidation_price"], now)[0])
            self.assertFalse(timing_entry_check(result, float("nan"), now)[0])

    def test_profit_reentry_requires_setup_started_after_exit(self):
        result = assess_entry_timing(frame_for(), "LONG", {})
        stamp = result["setup_start"]
        def exit_at(ms):
            return dict(direction="LONG", pnl_pct=.5,
                        exit_time=datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M:%S"))
        self.assertFalse(timing_entry_check(result, 104, last_exit=exit_at(stamp + 1000))[0])
        self.assertTrue(timing_entry_check(result, 104, last_exit=exit_at(stamp - 1000))[0])
        loss = exit_at(stamp + 1000)
        loss["pnl_pct"] = -.5
        self.assertTrue(timing_entry_check(result, 104, last_exit=loss)[0])

    def test_stale_unfinished_missing_and_gapped_candles_fail_closed(self):
        frame = frame_for()
        result = assess_entry_timing(frame, "LONG", {})
        for now in (result["timestamp"], result["timestamp"] + 2 * BAR_MS):
            self.assertFalse(timing_entry_check(result, 104, now)[0])
        self.assertFalse(timing_entry_check({}, 104)[0])
        frame.loc[55, "timestamp"] += 1
        self.assertFalse(assess_entry_timing(frame, "LONG", {})["confirmed"])

    def test_deadline_never_overrides_unconfirmed_timing(self):
        timing = {"confirmed": False, "reason": "구조 전환 대기"}
        self.assertEqual(scheduled_timing_check(timing, 100, False, 0)[:2], (False, "WAIT"))
        allowed, status, reason = scheduled_timing_check(timing, 100, True, 0)
        self.assertFalse(allowed)
        self.assertEqual(status, "NO_TRADE")
        self.assertIn("구조 전환 대기", reason)


class EngineTimingTests(unittest.TestCase):
    def test_engine_gates_candidates_and_uses_confirmation_price(self):
        from backend.strategy.volume_trend_engine import TradingAIEngine
        from backend.strategy.strategy import StrategyDecision
        from backend.risk.settings import RiskSettings
        from test_simple_futures_strategy import strategy_frame
        engine = TradingAIEngine()
        frame = strategy_frame("LONG")
        tail = frame_for()
        for key in tail.columns:
            frame.loc[130:219, key] = tail[key].to_numpy()
        candidate = StrategyDecision("LONG_RSI_RECLAIM", "LONG", "READY", 104, None, None, [], [])
        raw = [{"timestamp": i} for i in range(221)]
        frames = {"directions": {"5m": "LONG"}, "summaries": {}}
        with patch.object(engine.strategy, "evaluate", return_value=candidate), \
             patch.object(engine, "_analyze_frames", return_value=frames), \
             patch("backend.strategy.volume_trend_engine.add_indicators", return_value=frame) as indicators, \
             patch("backend.strategy.volume_trend_engine.load_risk_settings", return_value=RiskSettings()):
            result = engine.analyze_multi_timeframe({"5m": raw}, market={"last_price": 104})
            self.assertEqual(indicators.call_args_list[0].args[0], raw[:-1])
            self.assertEqual(result.direction, "LONG", result.reasons)
            self.assertGreaterEqual(result.entry_price, 104)
            self.assertEqual(result.diagnostics["entry_timing"], result.entry_timing)
            frame.loc[219, "close"] = 102
            result = engine.analyze_multi_timeframe({"5m": raw}, market={"last_price": 102})
            self.assertEqual(result.direction, "HOLD")
            self.assertFalse(result.entry_timing["LONG"]["confirmed"])

    def test_last_exit_lookup_uses_persisted_execution_history_and_mode(self):
        import backend.database as db
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "test.db"
            conn = sqlite3.connect(path)
            conn.execute("CREATE TABLE trades (id INTEGER, symbol TEXT, trade_type TEXT, "
                         "direction TEXT, result TEXT, exit_time TEXT)")
            conn.executemany("INSERT INTO trades VALUES (?,?,?,?,?,?)", [
                (1, "BTCUSDT", "PAPER", "LONG", "TP1", "2026-09-11 01:00:00"),
                (2, "BTCUSDT", "PLAN", "SHORT", "TP1", "2026-09-11 02:00:00"),
                (3, "BTCUSDT", "LIVE", "SHORT", "SL", "2026-09-11 03:00:00"),
                (4, "BTCUSDT", "PAPER", "SHORT", "OPEN", None),
            ])
            conn.commit()
            conn.close()
            def connect():
                connection = sqlite3.connect(path)
                connection.row_factory = sqlite3.Row
                return connection
            with patch.object(db, "get_connection", side_effect=connect):
                self.assertEqual(db.get_last_closed_trade("BTCUSDT", "PAPER")["id"], 1)
                self.assertEqual(db.get_last_closed_trade("BTCUSDT", "LIVE")["id"], 3)
                self.assertIsNone(db.get_last_closed_trade("ETHUSDT", "PAPER"))


class ServiceTimingTests(unittest.IsolatedAsyncioTestCase):
    def test_paper_full_size_uses_the_entire_margin_at_twenty_times_leverage(self):
        from api.services import trading_control_service as svc

        with patch.object(svc, "get_paper_account", return_value={"balance": 100.0}):
            full_size = svc._paper_full_leverage_size(80_000.0)

        self.assertEqual(full_size, 0.025)
        self.assertEqual(round(full_size * 0.50, 8), 0.0125)
        self.assertEqual(80_000.0 * full_size * 0.50 / 20, 50.0)

    def test_every_paper_entry_starts_with_fifty_then_reserves_two_twenty_fives(self):
        from api.services import trading_control_service as svc

        with patch.object(svc, "_paper_full_leverage_size", return_value=0.025):
            plan = svc._paper_three_stage_plan({
                "direction": "LONG", "entry_price": 80_000.0, "stop_loss": 79_600.0,
            })

        self.assertEqual(plan["position_size_percent"], 50.0)
        self.assertEqual(plan["position_size_btc"], 0.0125)
        self.assertEqual(plan["planned_total_notional_usdt"], 2_000.0)
        self.assertEqual(plan["planned_add_notional_usdt"], 500.0)
        self.assertEqual(plan["second_entry_price"], 79_750.0)
        self.assertEqual(plan["third_entry_price"], 79_500.0)
        self.assertEqual(plan["stop_loss"], 79_250.0)
        self.assertTrue(plan["paper_scale_in_plan"])

    async def test_additional_entry_keeps_exact_twenty_five_percent_notional(self):
        from api.services import trading_control_service as svc

        plan = {
            "direction": "LONG", "entry_price": 80_000.0,
            "stop_loss": 79_600.0, "take_profit_1": 80_500.0,
            "second_entry_price": 79_900.0,
        }
        analysis_run = {"pyramid": {
            "trade_id": 77, "direction": "LONG", "first_entry_price": 80_000.0,
            "risk_per_btc": 400.0, "add_notional_usdt": 500.0,
            "next_stage": 2, "last_candle_timestamp": 1, "result": plan,
        }}
        trader = Mock(
            is_open=True, open_id=77,
            open_data={"direction": "LONG", "entry": 80_000.0, "size": 0.0125},
        )
        trader.scale_in.return_value = (77, 79_966.6389)
        fake_state = SimpleNamespace(
            last_price=79_900.0,
            last_result={"diagnostics": {"metrics": {
                "timestamp": 2, "close": 79_900.0, "ema20": 79_800.0, "volume_ratio": 1.0,
            }}},
            add_log=lambda message: message,
        )
        with patch.object(svc, "state", fake_state), patch.object(svc, "paper_trader", trader), \
             patch.object(svc, "record_scheduled_entry_session"), \
             patch.object(svc, "_status_payload", return_value={}), \
             patch.object(svc, "manager", SimpleNamespace(broadcast=AsyncMock())), \
             patch.object(svc, "_send_trade_event_notification", AsyncMock()):
            completed = await svc._complete_scheduled_profit_add(
                "2026-10-20", "AUTO_77", "2026-10-20:AUTO_77", analysis_run,
            )

        self.assertTrue(completed)
        fill_price, added_size, _ = trader.scale_in.call_args.args
        self.assertEqual(fill_price, 79_900.0)
        self.assertAlmostEqual(fill_price * added_size, 500.0, places=3)

    async def test_paper_tp1_closes_the_entire_position_at_the_target(self):
        from api.services import trading_control_service as svc

        trader = Mock(
            open_id=77,
            open_data={
                "direction": "LONG", "entry": 100.0, "size": 2.0,
                "sl": 90.0, "tp1": 110.0, "tp2": 120.0,
                "position_size_percent": 100.0,
            },
        )
        trader.check_tp_sl.return_value = "TP1"
        trader.close_trade.return_value = (77, 9.94)
        fake_state = SimpleNamespace(
            trading_mode="PAPER_TRADING",
            add_log=lambda message: message,
        )
        with patch.object(svc, "state", fake_state), patch.object(svc, "paper_trader", trader), \
             patch.object(svc, "_cancel_scheduled_scale_in_after_exit", AsyncMock()), \
             patch.object(svc, "_status_payload", return_value={}), \
             patch.object(svc, "manager", SimpleNamespace(broadcast=AsyncMock())), \
             patch.object(svc, "_send_trade_event_notification", AsyncMock()), \
             patch.object(svc, "risk_mgr", Mock()):
            await svc._check_paper_tp_sl(111.0)

        trader.close_trade.assert_called_once()
        self.assertEqual(trader.close_trade.call_args.kwargs["exit_price"], 110.0)
        self.assertEqual(trader.close_trade.call_args.kwargs["result"], "TP1")
        trader.take_partial.assert_not_called()

    async def test_better_price_add_reprices_stop_and_take_profit_from_final_average(self):
        from api.services import trading_control_service as svc

        plan = {
            "direction": "LONG", "entry_price": 1000.0,
            "stop_loss": 500.0, "take_profit_1": 1600.0, "take_profit_2": 2200.0,
        }
        analysis_run = {"pyramid": {
            "trade_id": 77, "direction": "LONG", "first_entry_price": 1000.0,
            "original_stop": 500.0, "risk_per_btc": 500.0,
            "add_size_btc": 1.0, "target_size_btc": 4.0,
            "next_stage": 2, "last_add_price": 1000.0,
            "last_candle_timestamp": 1, "result": plan,
        }}
        trader = Mock(
            is_open=True, open_id=77,
            open_data={"direction": "LONG", "entry": 1000.0, "size": 2.0, "sl": 500.0},
        )
        trader.scale_in.return_value = (77, 966.6666666666666)
        fake_state = SimpleNamespace(
            last_price=900.0,
            last_result={"diagnostics": {"metrics": {
                "timestamp": 2, "close": 900.0, "ema20": 850.0, "volume_ratio": 1.0,
            }}},
            add_log=lambda message: message,
        )
        with patch.object(svc, "state", fake_state), patch.object(svc, "paper_trader", trader), \
             patch.object(svc, "record_scheduled_entry_session"), \
             patch.object(svc, "_status_payload", return_value={}), \
             patch.object(svc, "manager", SimpleNamespace(broadcast=AsyncMock())), \
             patch.object(svc, "_send_trade_event_notification", AsyncMock()):
            completed = await svc._complete_scheduled_profit_add(
                "2026-10-12", "MORNING", "2026-10-12:MORNING", analysis_run,
            )

        self.assertTrue(completed)
        repriced = trader.scale_in.call_args.args[2]
        average = repriced["average_entry_price"]
        self.assertAlmostEqual(average - repriced["stop_loss"], 500.0)
        self.assertAlmostEqual(repriced["take_profit_1"] - average, 600.0)
        self.assertAlmostEqual(repriced["take_profit_2"] - average, 1200.0)

    async def test_add_is_blocked_unless_price_strictly_improves_current_average(self):
        from api.services import trading_control_service as svc

        for direction, blocked_price, ema20 in (
            ("LONG", 1000.0, 900.0),
            ("LONG", 1100.0, 900.0),
            ("SHORT", 1000.0, 1100.0),
            ("SHORT", 900.0, 1100.0),
        ):
            plan = {
                "direction": direction, "entry_price": 1000.0,
                "stop_loss": 500.0 if direction == "LONG" else 1500.0,
                "take_profit_1": 1600.0 if direction == "LONG" else 400.0,
                "take_profit_2": 2200.0 if direction == "LONG" else 1.0,
            }
            pyramid = {
                "trade_id": 77, "direction": direction, "first_entry_price": 1000.0,
                "original_stop": plan["stop_loss"], "risk_per_btc": 500.0,
                "add_size_btc": 1.0, "target_size_btc": 4.0,
                "next_stage": 2, "last_add_price": 1000.0,
                "last_candle_timestamp": 1, "result": plan,
            }
            trader = Mock(
                is_open=True, open_id=77,
                open_data={"direction": direction, "entry": 1000.0, "size": 2.0},
            )
            fake_state = SimpleNamespace(
                last_price=blocked_price,
                last_result={"diagnostics": {"metrics": {
                    "timestamp": 2, "close": blocked_price,
                    "ema20": ema20, "volume_ratio": 1.0,
                }}},
            )
            with patch.object(svc, "state", fake_state), patch.object(svc, "paper_trader", trader):
                completed = await svc._complete_scheduled_profit_add(
                    "2026-10-12", "MORNING", "2026-10-12:MORNING", {"pyramid": pyramid},
                )
            self.assertFalse(completed)
            trader.scale_in.assert_not_called()
            self.assertEqual(pyramid["last_candle_timestamp"], 1)

    async def test_manual_three_stage_targets_are_better_than_the_first_entry(self):
        from api.services import trading_control_service as svc

        for direction, stop, expected in (
            ("LONG", 900.0, (750.0, 500.0)),
            ("SHORT", 1100.0, (1250.0, 1500.0)),
        ):
            fake_state = SimpleNamespace(
                pending_paper_order=None,
                add_log=lambda message: message,
            )
            payload = SimpleNamespace(
                direction=direction, entry_price=1000.0, stop_loss=stop,
                take_profit_1=1200.0 if direction == "LONG" else 800.0,
                take_profit_2=1400.0 if direction == "LONG" else 600.0,
            )
            with patch.object(svc, "state", fake_state), \
                 patch.object(svc, "paper_trader", Mock(is_open=False)), \
                 patch.object(svc, "_paper_full_leverage_size", return_value=4.0), \
                 patch.object(svc, "risk_mgr", Mock()), \
                 patch.object(svc, "_status_payload", return_value={"pending_entry": {}}), \
                 patch.object(svc, "manager", SimpleNamespace(broadcast=AsyncMock())), \
                 patch.object(svc, "_send_trade_event_notification", AsyncMock()):
                response = await svc.place_paper_pending_order(payload)

            self.assertTrue(response["ok"])
            plan = fake_state.pending_paper_order["result"]
            self.assertEqual(
                fake_state.pending_paper_order["expires_at"]
                - fake_state.pending_paper_order["created_at"],
                svc.MANUAL_PENDING_ORDER_TTL_SECONDS,
            )
            self.assertEqual(
                (plan["second_entry_price"], plan["third_entry_price"]), expected,
            )

    async def test_scheduled_deadline_forces_one_entry_without_volume_confirmation(self):
        from api.services import trading_control_service as svc
        result = dict(direction="HOLD", confidence=0, entry_price=104,
                      timeframe_directions={"5m": "LONG", "15m": "LONG"},
                      entry_timing={"LONG": {"confirmed": False, "reason": "새 눌림 대기"}})
        fake_state = SimpleNamespace(trading_mode="PAPER_TRADING", auto_trade_enabled=True,
            emergency_stopped=False, last_price=104, last_result=result,
            pending_paper_order=None, pending_live_order=None, paper_account_start_trade_id=None,
            add_log=lambda message: message)
        trader = Mock(is_open=False)
        trader.open_trade.return_value = 77
        analysis_runs = {}
        risk = Mock()
        risk.check_mandatory_session_entry.return_value = (True, "")
        with patch.object(svc, "state", fake_state), patch.object(svc, "paper_trader", trader), \
             patch.object(svc, "_scheduled_analysis_runs", analysis_runs), \
             patch.object(svc, "get_scheduled_entry_session", return_value=None), \
             patch.object(svc, "_worker_analyze", return_value=(result, [])), \
             patch.object(svc, "seconds_until_session_end", return_value=590) as remaining, \
             patch.object(svc, "get_recent_candles", return_value=[]), \
             patch.object(svc, "_paper_full_leverage_size", return_value=.02), \
             patch.object(svc, "record_scheduled_entry_session"), \
             patch.object(svc, "risk_mgr", risk), \
             patch.object(svc, "_status_payload", return_value={}), \
             patch.object(svc, "manager", SimpleNamespace(broadcast=AsyncMock())), \
             patch.object(svc, "_send_trade_event_notification", AsyncMock()):
            await svc._execute_scheduled_entry("2026-09-14", "EVENING")
            trader.open_trade.assert_not_called()
            analysis_runs["2026-09-14:EVENING"]["last_analysis_at"] = 0
            remaining.return_value = 240
            await svc._execute_scheduled_entry("2026-09-14", "EVENING")

        trader.open_trade.assert_called_once()
        self.assertIsNone(fake_state.pending_paper_order)
        direction, plan = trader.open_trade.call_args.args
        self.assertEqual(direction, "LONG")
        self.assertEqual(plan["position_size_percent"], 50)
        self.assertEqual(plan["position_size_btc"], .01)
        self.assertIsNotNone(plan["stop_loss"])
        self.assertEqual(plan["entry_price"], fake_state.last_price)

    async def test_existing_scheduled_paper_limit_fills_immediately_at_current_price(self):
        from api.services import trading_control_service as svc

        pending = {
            "direction": "LONG",
            "result": {
                "direction": "LONG", "strategy_signal": "SCHEDULED_EVENING_LONG",
                "entry_price": 100, "stop_loss": 90, "take_profit_1": 120,
            },
            "created_at": 1,
            "expires_at": None,
            "price_triggered_only": True,
            "scheduled_session_date": "2026-09-14",
            "scheduled_session_key": "EVENING",
            "scheduled_run_key": "2026-09-14:EVENING",
        }
        fake_state = SimpleNamespace(
            pending_paper_order=pending, pending_live_order=None,
            last_result={}, paper_account_start_trade_id=None,
            add_log=lambda message: message,
        )
        trader = Mock(is_open=False)
        trader.open_trade.return_value = 77
        with patch.object(svc, "state", fake_state), patch.object(svc, "paper_trader", trader), \
             patch.object(svc, "_paper_full_leverage_size", return_value=.02), \
             patch.object(svc, "_scheduled_analysis_runs", {}), \
             patch.object(svc, "record_scheduled_entry_session"), \
             patch.object(svc, "_status_payload", return_value={}), \
             patch.object(svc, "manager", SimpleNamespace(broadcast=AsyncMock())), \
             patch.object(svc, "_send_filled_position_email", AsyncMock()):
            await svc._check_pending_paper_entry(104)

        trader.open_trade.assert_called_once()
        _, plan = trader.open_trade.call_args.args
        self.assertEqual(plan["entry_price"], 104)
        self.assertIsNone(fake_state.pending_paper_order)

    async def test_scheduled_paper_entry_skips_pending_state_and_fills_now(self):
        from api.services import trading_control_service as svc

        plan = {
            "direction": "LONG", "entry_price": 100,
            "stop_loss": 90, "take_profit_1": 120,
        }
        fake_state = SimpleNamespace(
            last_price=104, last_result={}, pending_paper_order=None,
            paper_account_start_trade_id=None, add_log=lambda message: message,
        )
        trader = Mock(is_open=False)

        def open_now(*_args):
            trader.is_open = True
            return 77

        trader.open_trade.side_effect = open_now
        notifier = AsyncMock()
        with patch.object(svc, "state", fake_state), patch.object(svc, "paper_trader", trader), \
             patch.object(svc, "_scheduled_analysis_runs", {}), \
             patch.object(svc, "_paper_full_leverage_size", return_value=.02), \
             patch.object(svc, "record_scheduled_entry_session"), \
             patch.object(svc, "risk_mgr", Mock()), \
             patch.object(svc, "_status_payload", return_value={}), \
             patch.object(svc, "manager", SimpleNamespace(broadcast=AsyncMock())), \
             patch.object(svc, "_send_trade_event_notification", notifier):
            entered = await svc._execute_scheduled_paper_entry(
                "2026-09-14", "EVENING", "2026-09-14:EVENING", "LONG", plan,
            )

        self.assertTrue(entered)
        trader.open_trade.assert_called_once()
        direction, plan = trader.open_trade.call_args.args
        self.assertEqual(direction, "LONG")
        self.assertEqual(plan["entry_price"], 104)
        self.assertIsNone(fake_state.pending_paper_order)
        self.assertEqual(notifier.await_args.args[0], "ENTRY")

    async def test_live_deadline_uses_market_order_instead_of_waiting_for_limit(self):
        from api.services import trading_control_service as svc

        result = dict(
            direction="HOLD", confidence=0, entry_price=104,
            timeframe_directions={"5m": "SHORT", "15m": "SHORT", "1H": "SHORT"},
        )
        fake_state = SimpleNamespace(
            trading_mode="LIVE_TRADING", auto_trade_enabled=True,
            emergency_stopped=False, last_price=104, last_result=result,
            cached_positions=[], pending_paper_order=None, pending_live_order=None,
            pending_live_order_id=None, add_log=lambda message: message,
        )
        private = Mock()
        private.place_market_order.return_value = {"orderId": "market-1"}
        risk = Mock()
        risk.check_mandatory_session_entry.return_value = (True, "")
        settings = SimpleNamespace(
            live_trading_allowed=True, order_size_btc=.02,
            stop_gap_min_usdt=400, stop_gap_max_usdt=600,
            atr_stop_multiplier=1, take_profit_1_min_usdt=500,
            take_profit_1_max_usdt=800, take_profit_2_usdt=1200,
        )
        with patch.object(svc, "state", fake_state), \
             patch.object(svc, "private_client", private), \
             patch.object(svc, "risk_cfg", settings), \
             patch.object(svc, "risk_mgr", risk), \
             patch.object(svc, "_scheduled_analysis_runs", {}), \
             patch.object(svc, "get_scheduled_entry_session", return_value=None), \
             patch.object(svc, "seconds_until_session_end", return_value=240), \
             patch.object(svc, "get_recent_candles", return_value=[]), \
             patch.object(svc, "record_scheduled_entry_session"), \
             patch.object(svc, "_status_payload", return_value={}), \
             patch.object(svc, "manager", SimpleNamespace(broadcast=AsyncMock())), \
             patch.object(svc, "_send_trade_event_notification", AsyncMock()):
            entered = await svc._execute_scheduled_entry("2026-09-14", "EVENING")

        self.assertTrue(entered)
        private.place_market_order.assert_called_once_with("sell", "0.01", "open")
        private.place_limit_order.assert_not_called()
        self.assertEqual(fake_state.pending_live_order_id, "market-1")

    async def test_new_session_keeps_previous_position_when_direction_matches(self):
        from api.services import trading_control_service as svc
        result = dict(
            direction="HOLD", confidence=0, entry_price=104,
            timeframe_directions={"5m": "LONG", "15m": "LONG"},
        )
        fake_state = SimpleNamespace(
            trading_mode="PAPER_TRADING", auto_trade_enabled=True,
            emergency_stopped=False, last_price=104, last_result=result,
            pending_paper_order=None, pending_live_order=None,
            paper_account_start_trade_id=None,
            add_log=lambda message: message,
        )
        trader = Mock(
            is_open=True, open_id=55,
            open_data={"direction": "LONG", "entry": 100, "size": .01},
        )
        trader.force_close.return_value = (55, 0.25)
        trader.open_trade.return_value = 77
        risk = Mock()
        risk.check_mandatory_session_entry.return_value = (True, "")
        runs = {}
        with patch.object(svc, "state", fake_state), patch.object(svc, "paper_trader", trader), \
             patch.object(svc, "_scheduled_analysis_runs", runs), \
             patch.object(svc, "get_scheduled_entry_session", return_value=None), \
             patch.object(svc, "_worker_analyze", return_value=(result, [])), \
             patch.object(svc, "seconds_until_session_end", return_value=30), \
             patch.object(svc, "get_recent_candles", return_value=[]), \
             patch.object(svc, "_paper_full_leverage_size", return_value=.02), \
             patch.object(svc, "_cancel_scheduled_scale_in_after_exit", AsyncMock()), \
             patch.object(svc, "risk_mgr", risk), \
             patch.object(svc, "record_scheduled_entry_session") as record, \
             patch.object(svc, "_status_payload", return_value={}), \
             patch.object(svc, "manager", SimpleNamespace(broadcast=AsyncMock())), \
             patch.object(svc, "_send_trade_event_notification", AsyncMock()):
            entered = await svc._execute_scheduled_entry("2026-09-14", "EVENING")

        self.assertTrue(entered)
        trader.force_close.assert_not_called()
        trader.open_trade.assert_not_called()
        self.assertEqual(record.call_args.args[2], "CARRIED_POSITION")

    async def test_new_session_does_not_close_manual_three_stage_position(self):
        from api.services import trading_control_service as svc
        fake_state = SimpleNamespace(
            trading_mode="PAPER_TRADING", auto_trade_enabled=True,
            emergency_stopped=False, last_price=104,
        )
        trader = Mock(
            is_open=True,
            open_data={
                "direction": "SHORT", "entry": 100, "size": .01,
                "manual_position": True,
            },
        )
        with patch.object(svc, "state", fake_state), patch.object(svc, "paper_trader", trader), \
             patch.object(svc, "_scheduled_analysis_runs", {}), \
             patch.object(svc, "get_scheduled_entry_session", return_value=None):
            entered = await svc._execute_scheduled_entry("2026-09-14", "EVENING")

        self.assertFalse(entered)
        trader.force_close.assert_not_called()

    async def test_session_rotation_can_still_be_blocked_by_account_safety(self):
        from api.services import trading_control_service as svc
        result = dict(
            direction="HOLD", confidence=0, entry_price=104,
            timeframe_directions={"5m": "LONG", "15m": "LONG"},
            entry_timing={"LONG": {"confirmed": False, "reason": "새 눌림 대기"}},
        )
        fake_state = SimpleNamespace(
            trading_mode="PAPER_TRADING", auto_trade_enabled=True,
            emergency_stopped=False, last_price=104, last_result=result,
            pending_paper_order=None, pending_live_order=None,
            paper_account_start_trade_id=None, add_log=lambda message: message,
        )
        trader = Mock(
            is_open=True, open_id=55,
            open_data={
                "direction": "SHORT", "entry": 110, "size": .01,
                "sl": 120, "tp1": 100, "tp2": 95,
                "position_size_percent": 100,
            },
        )
        trader.force_close.return_value = (55, -0.5)
        trader.open_trade.return_value = 77
        risk = Mock()
        risk.check_mandatory_session_entry.return_value = (False, "일일 손실 한도")
        with patch.object(svc, "state", fake_state), patch.object(svc, "paper_trader", trader), \
             patch.object(svc, "_scheduled_analysis_runs", {}), \
             patch.object(svc, "get_scheduled_entry_session", return_value=None), \
             patch.object(svc, "_worker_analyze", return_value=(result, [])), \
             patch.object(svc, "seconds_until_session_end", return_value=30), \
             patch.object(svc, "get_recent_candles", return_value=[]), \
             patch.object(svc, "_cancel_scheduled_scale_in_after_exit", AsyncMock()), \
             patch.object(svc, "risk_mgr", risk), \
             patch.object(svc, "_status_payload", return_value={}), \
             patch.object(svc, "manager", SimpleNamespace(broadcast=AsyncMock())), \
             patch.object(svc, "_send_trade_event_notification", AsyncMock()), \
             patch.object(svc, "_send_filled_position_email", AsyncMock()):
            switched = await svc._execute_scheduled_entry("2026-09-14", "EVENING")

        self.assertFalse(switched)
        trader.force_close.assert_called_once_with(104.0)

    def test_scheduled_dynamic_pullback_uses_volume_contraction_and_restart(self):
        from api.services import trading_control_service as svc

        def result(timestamp, open_, high, low, close, volume_ratio):
            return {
                "timestamp": timestamp,
                "diagnostics": {"metrics": {
                    "timestamp": timestamp, "open": open_, "high": high,
                    "low": low, "close": close, "volume_ratio": volume_ratio,
                    "ema20": 110, "vwap": 109, "atr14": 10,
                }},
            }

        split = {
            "direction": "LONG", "first_entry_price": 115.0,
            "last_candle_timestamp": 0, "impulse": None, "pullback": None,
        }
        action, _ = svc._advance_scheduled_pullback(
            split, result(1, 101, 110, 100, 109, 2.0), 109,
        )
        self.assertEqual(action, "WAIT")
        self.assertIsNotNone(split["impulse"])

        action, _ = svc._advance_scheduled_pullback(
            split, result(2, 118, 119, 112, 114, 1.2), 113,
        )
        self.assertEqual(action, "WAIT")
        self.assertAlmostEqual(split["pullback"]["ratio"], 7 / 19)

        action, reason = svc._advance_scheduled_pullback(
            split, result(3, 114, 121, 113, 120, 1.3), 114,
        )
        self.assertEqual(action, "FILL")
        self.assertIn("거래량 재확대", reason)

    def test_scheduled_dynamic_short_pullback_improves_average(self):
        from api.services import trading_control_service as svc

        def result(timestamp, open_, high, low, close, volume_ratio):
            return {
                "timestamp": timestamp,
                "diagnostics": {"metrics": {
                    "timestamp": timestamp, "open": open_, "high": high,
                    "low": low, "close": close, "volume_ratio": volume_ratio,
                }},
            }

        split = {
            "direction": "SHORT", "first_entry_price": 112.0,
            "last_candle_timestamp": 0, "impulse": None, "pullback": None,
        }
        self.assertEqual(
            svc._advance_scheduled_pullback(
                split, result(1, 119, 120, 110, 111, 2.0), 111,
            )[0],
            "WAIT",
        )
        self.assertEqual(
            svc._advance_scheduled_pullback(
                split, result(2, 112, 115, 111, 114, 1.0), 114,
            )[0],
            "WAIT",
        )
        action, _ = svc._advance_scheduled_pullback(
            split, result(3, 114, 115, 108, 109, 1.2), 113,
        )
        self.assertEqual(action, "FILL")

    def test_scheduled_invalid_wave_keeps_second_half_plan_and_rearms(self):
        from api.services import trading_control_service as svc

        def result(timestamp, open_, high, low, close, volume_ratio):
            return {"timestamp": timestamp, "diagnostics": {"metrics": {
                "timestamp": timestamp, "open": open_, "high": high,
                "low": low, "close": close, "volume_ratio": volume_ratio,
            }}}

        split = {
            "direction": "LONG", "first_entry_price": 115.0,
            "last_candle_timestamp": 1,
            "impulse": {
                "timestamp": 1, "open": 101, "high": 110, "low": 100,
                "close": 109, "volume_ratio": 2.0,
                "origin": 100, "favorable_extreme": 110,
            },
            "pullback": None,
        }
        action, reason = svc._advance_scheduled_pullback(
            split, result(2, 105, 106, 94, 95, 1.0), 95,
        )
        self.assertEqual(action, "WAIT")
        self.assertIn("2차 계획 유지", reason)
        self.assertIsNone(split["impulse"])

        action, reason = svc._advance_scheduled_pullback(
            split, result(3, 96, 112, 95, 111, 2.2), 111,
        )
        self.assertEqual(action, "WAIT")
        self.assertIn("충격봉 확인", reason)
        self.assertIsNotNone(split["impulse"])

    def test_scheduled_worse_pullback_does_not_replace_better_price(self):
        from api.services import trading_control_service as svc

        def result(timestamp, open_, high, low, close, volume_ratio):
            return {"timestamp": timestamp, "diagnostics": {"metrics": {
                "timestamp": timestamp, "open": open_, "high": high,
                "low": low, "close": close, "volume_ratio": volume_ratio,
            }}}

        split = {
            "direction": "LONG", "first_entry_price": 125.0,
            "last_candle_timestamp": 1,
            "impulse": {
                "timestamp": 1, "open": 101, "high": 120, "low": 100,
                "close": 119, "volume_ratio": 2.0,
                "origin": 100, "favorable_extreme": 120,
            },
            "pullback": None,
        }
        svc._advance_scheduled_pullback(
            split, result(2, 118, 119, 112, 114, 1.0), 114,
        )
        self.assertEqual(split["pullback"]["close"], 114)
        action, reason = svc._advance_scheduled_pullback(
            split, result(3, 116, 118, 111, 115, 0.9), 115,
        )
        self.assertEqual(action, "WAIT")
        self.assertEqual(split["pullback"]["close"], 114)
        self.assertIn("기존의 더 좋은 2차 후보", reason)

    def test_open_first_half_restores_profit_pyramid_plan(self):
        from api.services import trading_control_service as svc

        trader = Mock(
            is_open=True,
            open_id=77,
            open_data={
                "direction": "LONG", "entry": 1000.0, "size": 1.0,
                "sl": 900.0, "tp1": 1200.0, "tp2": 1300.0,
                "position_size_percent": 50.0, "entry_stage": 1,
            },
        )
        row = {
            "id": 77, "direction": "LONG", "entry_price": 1000.0,
            "entry_time": "2026-09-29 00:27:07", "stop_loss": 900.0,
            "take_profit_1": 1200.0, "take_profit_2": 1300.0,
            "size_btc": 1.0, "entry_stage": 1, "position_size_percent": 50.0,
            "risk_reward": 1.0, "confidence": 0, "long_prob": 50,
            "short_prob": 50, "tf_directions": "{}",
            "entry_reason": "고정 진입 세션 MORNING: 재시작 복구",
        }
        runs = {}
        with patch.object(svc, "paper_trader", trader), \
             patch.object(svc, "_scheduled_analysis_runs", runs), \
             patch.object(svc, "get_open_trade", return_value=row):
            restored = svc._restore_open_scheduled_scale_in()

        self.assertTrue(restored)
        pyramid = runs["2026-09-29:MORNING"]["pyramid"]
        self.assertEqual(pyramid["add_size_btc"], 0.5)
        self.assertEqual(pyramid["target_size_btc"], 2.0)
        self.assertEqual(pyramid["result"]["stop_loss"], 250.0)
        self.assertEqual(pyramid["result"]["second_entry_price"], 750.0)
        self.assertEqual(pyramid["result"]["third_entry_price"], 500.0)
        self.assertTrue(pyramid["restored"])

    async def test_scheduled_pullback_scale_in_reprices_protection_from_final_average(self):
        from api.services import trading_control_service as svc
        result = {
            "direction": "LONG", "entry_price": 1000.0,
            "stop_loss": 900.0, "take_profit_1": 1100.0, "take_profit_2": 1150.0,
        }
        split = {
            "direction": "LONG", "first_entry_price": 1000.0,
            "second_size_btc": 1.0, "result": result,
            "last_candle_timestamp": 2,
            "impulse": {
                "timestamp": 1, "open": 960.0, "high": 1020.0, "low": 950.0,
                "close": 1010.0, "volume_ratio": 2.0,
                "origin": 950.0, "favorable_extreme": 1020.0,
            },
            "pullback": {
                "timestamp": 2, "open": 1010.0, "high": 1000.0, "low": 980.0,
                "close": 985.0, "volume_ratio": 0.8, "ratio": 40 / 70,
            },
        }
        analysis_run = {"scale_in": split}
        runs = {"2026-09-14:EVENING": analysis_run}
        latest = {"timestamp": 3, "diagnostics": {"metrics": {
            "timestamp": 3, "open": 985.0, "high": 1005.0, "low": 982.0,
            "close": 1002.0, "volume_ratio": 1.0, "ema20": 990.0,
            "vwap": 992.0, "atr14": 50.0,
        }}}
        state = SimpleNamespace(last_price=990.0, last_result=latest, add_log=lambda message: message)
        trader = Mock(is_open=True, open_data={
            "entry": 1000.0, "size": 1.0, "sl": 900.0,
            "tp1": 1100.0, "tp2": 1150.0,
        })
        trader.scale_in.return_value = (77, 995.0)
        with patch.object(svc, "state", state), patch.object(svc, "paper_trader", trader), \
             patch.object(svc, "_scheduled_analysis_runs", runs), \
             patch.object(svc, "record_scheduled_entry_session"), \
             patch.object(svc, "_status_payload", return_value={}), \
             patch.object(svc, "manager", SimpleNamespace(broadcast=AsyncMock())), \
             patch.object(svc, "_send_trade_event_notification", AsyncMock()):
            completed = await svc._complete_scheduled_paper_scale_in(
                "2026-09-14", "EVENING", "2026-09-14:EVENING", analysis_run,
            )

        self.assertTrue(completed)
        fill_price, added_size, plan = trader.scale_in.call_args.args
        self.assertEqual((fill_price, added_size), (990.0, 1.0))
        self.assertEqual(plan["average_entry_price"], 995.0)
        self.assertEqual(plan["entry_stage"], 2)
        self.assertEqual(plan["position_size_percent"], 100.0)
        self.assertEqual(plan["stop_loss"], 895.0)
        self.assertEqual(plan["take_profit_1"], 1145.0)
        self.assertNotIn("2026-09-14:EVENING", runs)

    async def test_scheduled_scale_in_sets_stop_only_after_second_fill(self):
        from api.services import trading_control_service as svc
        split = {
            "direction": "LONG", "first_entry_price": 1000.0,
            "second_size_btc": 1.0, "last_candle_timestamp": 2,
            "impulse": {
                "timestamp": 1, "open": 960.0, "high": 1020.0, "low": 950.0,
                "close": 1010.0, "volume_ratio": 2.0,
                "origin": 950.0, "favorable_extreme": 1020.0,
            },
            "pullback": {
                "timestamp": 2, "open": 1010.0, "high": 1000.0, "low": 980.0,
                "close": 985.0, "volume_ratio": 0.8, "ratio": 40 / 70,
            },
            "result": {
                "direction": "LONG", "entry_price": 1000.0,
                "stop_loss": 900.0, "take_profit_1": 1100.0,
            },
        }
        analysis_run = {"scale_in": split}
        latest = {"timestamp": 3, "diagnostics": {"metrics": {
            "timestamp": 3, "open": 985.0, "high": 1005.0, "low": 982.0,
            "close": 1002.0, "volume_ratio": 1.0,
        }}}
        state = SimpleNamespace(
            last_price=895.0,
            last_result=latest,
            add_log=lambda message: message,
        )
        trader = Mock(is_open=True, open_data={
            "entry": 1000.0, "size": 1.0, "sl": None,
        })
        trader.scale_in.return_value = (77, 947.5)
        with patch.object(svc, "state", state), patch.object(svc, "paper_trader", trader), \
             patch.object(svc, "record_scheduled_entry_session"), \
             patch.object(svc, "_status_payload", return_value={}), \
             patch.object(svc, "manager", SimpleNamespace(broadcast=AsyncMock())), \
             patch.object(svc, "_send_trade_event_notification", AsyncMock()):
            completed = await svc._complete_scheduled_paper_scale_in(
                "2026-09-14", "EVENING", "2026-09-14:EVENING", analysis_run,
            )

        self.assertTrue(completed)
        plan = trader.scale_in.call_args.args[2]
        self.assertEqual(plan["average_entry_price"], 947.5)
        self.assertEqual(plan["stop_loss"], 847.5)
        self.assertEqual(plan["take_profit_1"], 1097.5)

    async def test_normal_entry_blocked_before_order_when_setup_predates_profit(self):
        from api.services import trading_control_service as svc
        timing = assess_entry_timing(frame_for(), "LONG", {})
        now = timing["timestamp"] + BAR_MS + 1000
        trade = dict(direction="LONG", pnl_pct=.5, exit_time=datetime.fromtimestamp(
            (timing["setup_start"] + 1000) / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M:%S"))
        state = SimpleNamespace(auto_trade_enabled=True, trading_mode="PAPER_TRADING",
            last_price=104, pending_paper_order=None, add_log=lambda message: message)
        with patch.object(svc, "state", state), patch.object(svc, "active_scheduled_session", return_value=None), \
             patch.object(svc, "get_last_closed_trade", return_value=trade), \
             patch.object(svc.time, "time", return_value=now / 1000), \
             patch.object(svc, "manager", SimpleNamespace(broadcast=AsyncMock())), \
             patch.object(svc, "_auto_paper_trade", AsyncMock()) as order:
            await svc._check_auto_trade(dict(direction="LONG", confidence=85, entry_timing={"LONG": timing}))
            order.assert_not_called()

    async def test_normal_loop_does_not_trade_outside_active_sessions(self):
        from api.services import trading_control_service as svc
        timing = assess_entry_timing(frame_for(), "LONG", {})
        now = timing["timestamp"] + BAR_MS + 1000
        state = SimpleNamespace(auto_trade_enabled=True, trading_mode="PAPER_TRADING",
            last_price=104, pending_paper_order=None, cached_positions=[], add_log=lambda message: message)
        risk = Mock()
        risk.check_entry.return_value = (True, "")
        with patch.object(svc, "state", state), patch.object(svc, "active_scheduled_session", return_value=None), \
             patch.object(svc, "get_last_closed_trade", return_value=None), \
             patch.object(svc.time, "time", return_value=now / 1000), \
             patch.object(svc, "risk_mgr", risk), patch.object(svc, "engine", Mock()), \
             patch.object(svc, "_auto_paper_trade", AsyncMock(return_value=True)) as order:
            await svc._check_auto_trade(dict(direction="LONG", confidence=85, entry_timing={"LONG": timing}))
            order.assert_not_awaited()

    async def test_pending_order_cannot_fill_after_structure_breaks(self):
        from api.services import trading_control_service as svc
        timing = assess_entry_timing(frame_for(), "LONG", {})
        now = timing["timestamp"] + BAR_MS + 1000
        result = dict(direction="LONG", confidence=85, entry_grade="A", entry_price=104,
                      entry_timing={"LONG": timing})
        state = SimpleNamespace(trading_mode="PAPER_TRADING", last_price=99,
            pending_paper_order={"direction": "LONG", "result": result},
            last_result=result, add_log=lambda message: message)
        trader = Mock(is_open=False)
        with patch.object(svc, "state", state), patch.object(svc, "paper_trader", trader), \
             patch.object(svc, "get_last_closed_trade", return_value=None), \
             patch.object(svc.time, "time", return_value=now / 1000), \
             patch.object(svc, "_status_payload", return_value={}), \
             patch.object(svc, "manager", SimpleNamespace(broadcast=AsyncMock())):
            await svc._check_pending_paper_entry(99)
            self.assertIsNone(state.pending_paper_order)
            trader.open_trade.assert_not_called()

    async def test_manual_paper_limit_order_expires_after_seven_hours(self):
        from api.services import trading_control_service as svc
        pending = {
            "direction": "SHORT",
            "result": {"strategy_signal": "MANUAL_SHORT_LIMIT", "entry_price": 100},
            "created_at": 1,
            "expires_at": 1 + svc.MANUAL_PENDING_ORDER_TTL_SECONDS,
        }
        state = SimpleNamespace(
            pending_paper_order=pending, pending_live_order=None,
            last_result={"direction": "SHORT"}, auto_trade_enabled=True,
            emergency_stopped=False, add_log=lambda message: message,
        )
        manager = SimpleNamespace(broadcast=AsyncMock())
        with patch.object(svc, "state", state), \
             patch.object(svc, "manager", manager), \
             patch.object(svc, "_status_payload", return_value={}), \
             patch.object(svc, "_check_auto_trade", AsyncMock()) as auto_trade:
            before_expiry = await svc._expire_pending_order_if_needed(
                now=pending["expires_at"] - 1,
            )
            expired = await svc._expire_pending_order_if_needed(
                now=pending["expires_at"],
            )

        self.assertFalse(before_expiry)
        self.assertTrue(expired)
        self.assertIsNone(state.pending_paper_order)
        auto_trade.assert_not_awaited()

    async def test_manual_live_limit_order_is_cancelled_after_seven_hours(self):
        from api.services import trading_control_service as svc
        expires_at = 100 + svc.MANUAL_PENDING_ORDER_TTL_SECONDS
        pending = {
            "direction": "LONG", "entry_price": 100.0, "order_id": "manual-1",
            "manual_order": True, "created_at": 100, "expires_at": expires_at,
        }
        state = SimpleNamespace(
            pending_paper_order=None, pending_live_order=pending,
            pending_live_order_id="manual-1", last_result={"direction": "LONG"},
            auto_trade_enabled=True, emergency_stopped=False,
            add_log=lambda message: message,
        )
        private = Mock()
        with patch.object(svc, "state", state), \
             patch.object(svc, "private_client", private), \
             patch.object(svc, "manager", SimpleNamespace(broadcast=AsyncMock())), \
             patch.object(svc, "_status_payload", return_value={}), \
             patch.object(svc, "_check_auto_trade", AsyncMock()) as auto_trade:
            expired = await svc._expire_pending_order_if_needed(now=expires_at)

        self.assertTrue(expired)
        private.cancel_order.assert_called_once_with("manual-1")
        self.assertIsNone(state.pending_live_order)
        self.assertIsNone(state.pending_live_order_id)
        auto_trade.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
