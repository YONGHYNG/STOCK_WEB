"""Run comparable backtests with point-in-time universe membership."""

import argparse
import json
import sqlite3
from bisect import bisect_right
from contextlib import closing
from pathlib import Path

import pandas as pd

from backend.config import DATA_DIR
from backend.quant.backtest import Settings, run
from backend.quant.collector import utc_ms
from backend.quant.features import load_features
from backend.quant.public_api import DAY_MS, TIMEFRAMES
from backend.quant.strategies import RULES, STRATEGIES, pair_signals, probability, regime_switch


def research_frame(db, symbol, timeframe, start, end):
    frame = load_features(db, symbol, timeframe, start, end)
    step = TIMEFRAMES[timeframe]
    events = pd.read_sql_query(
        "SELECT timestamp / ? * ? AS timestamp, "
        "SUM(CASE WHEN side='buy' THEN amount ELSE 0 END) AS liquidation_long, "
        "SUM(CASE WHEN side='sell' THEN amount ELSE 0 END) AS liquidation_short "
        "FROM liquidations WHERE symbol=? AND source='ws_quote' AND timestamp>=? AND timestamp<? GROUP BY 1",
        db, params=(step, step, symbol, start // step * step, end // step * step),
    ).astype({"timestamp": "int64"})
    return frame.merge(events, on="timestamp", how="left", sort=False)


def universe_eligibility(db, *, present_cohort=False):
    if present_cohort:
        current = {symbol for symbol, in db.execute("SELECT symbol FROM contracts WHERE active=1")}
        return lambda symbol, stamp: symbol in current
    changes = {}
    for symbol, stamp, active in db.execute(
        "SELECT symbol, observed_ms, active FROM universe_changes ORDER BY symbol, observed_ms"
    ):
        changes.setdefault(symbol, []).append((stamp, active))

    def eligible(symbol, stamp):
        rows = changes.get(symbol, ())
        pos = bisect_right(rows, (stamp, 1))
        return bool(pos and rows[pos - 1][1])

    return eligible


def strategy_signals(frames, strategy, settings, options=None, diagnostics=None):
    options = options or {}
    if strategy == "pair":
        if len(frames) != 2:
            raise ValueError("Pair requires exactly two ordered symbols")
        return dict(zip(frames, pair_signals(*frames.values(), **options)))
    if strategy == "probability":
        cost = 2 * (settings.taker_fee + settings.slippage)
        signals = {}
        for symbol, frame in frames.items():
            signal, estimates, folds = probability(frame, cost, **options)
            spread = frame["spread_bps"].fillna(0) / 10_000
            after_spread = estimates["expected_long"].where(signal > 0, estimates["expected_short"]) > spread
            signals[symbol] = signal.where(signal.isna() | after_spread, 0)
            if diagnostics is not None:
                diagnostics[symbol] = folds
        return signals
    if strategy == "regime_switch":
        return {symbol: regime_switch(frame, **options)[0] for symbol, frame in frames.items()}
    return {symbol: RULES[strategy](frame, **options) for symbol, frame in frames.items()}


def compare(db, symbols, timeframe, start, end, strategies, settings, present_cohort=False, evaluation_start=None,
            strategy_options=None):
    frames = {symbol: research_frame(db, symbol, timeframe, start, end) for symbol in symbols}
    frames = {symbol: frame for symbol, frame in frames.items() if not frame.empty}
    eligible = universe_eligibility(db, present_cohort=present_cohort)
    settlements = list(db.execute(
        "SELECT timestamp,symbol,rate FROM funding WHERE timestamp>=? AND timestamp<? ORDER BY timestamp", (start, end)
    ))
    result = {}
    for name in strategies:
        if name == "pair" and len(frames) != 2:
            result[name] = {"reason": "requires two symbols with data"}
            continue
        diagnostics = {}
        signals = strategy_signals(frames, name, settings, (strategy_options or {}).get(name), diagnostics)
        test_frames = frames
        if evaluation_start is not None:
            masks = {s: f.timestamp >= evaluation_start for s, f in frames.items()}
            test_frames = {s: f.loc[masks[s]] for s, f in frames.items()}
            signals = {s: signal.loc[masks[s]] for s, signal in signals.items()}
        summary, trades = run(test_frames, signals, settings, funding=settlements,
                              eligible=eligible, strategy=name)
        result[name] = {"metrics": summary, "trades": trades,
                        "signal_observations": {s: int(signal.notna().sum()) for s, signal in signals.items()}}
        if name == "probability":
            result[name]["model_validation"] = diagnostics
    return {"universe": "present_cohort" if present_cohort else "observed_as_of",
            "symbols_with_candles": list(frames), "strategies": result}


def main():
    parser = argparse.ArgumentParser(description="Compare Bitget research strategies")
    parser.add_argument("--db", type=Path, default=DATA_DIR / "quant_market.db")
    parser.add_argument("--symbols", nargs="+")
    parser.add_argument("--timeframe", choices=TIMEFRAMES, default="5m")
    parser.add_argument("--days", type=int, default=7)
    parser.add_argument("--strategies", nargs="+", choices=STRATEGIES, default=list(RULES))
    parser.add_argument("--settings", type=Path)
    parser.add_argument("--strategy-options", type=Path)
    parser.add_argument("--present-cohort", action="store_true")
    parser.add_argument("--walk-forward", type=int, default=0, metavar="FOLD_DAYS")
    args = parser.parse_args()
    if args.days < 1 or not 0 <= args.walk_forward < args.days:
        parser.error("Require positive --days and 0 <= --walk-forward < --days")
    cfg = Settings(**json.loads(args.settings.read_text(encoding="utf-8"))) if args.settings else Settings()
    options = json.loads(args.strategy_options.read_text(encoding="utf-8")) if args.strategy_options else {}
    end = utc_ms()
    start = end - args.days * DAY_MS
    with closing(sqlite3.connect(args.db.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        symbols = list(dict.fromkeys(s.upper() for s in args.symbols)) if args.symbols else [
            s for s, in db.execute("SELECT symbol FROM contracts ORDER BY symbol")]
        if args.walk_forward:
            window = args.walk_forward * DAY_MS
            reports = []
            for split in range(start + window, end, window):
                report = compare(db, symbols, args.timeframe, start, min(split + window, end), args.strategies,
                                 cfg, args.present_cohort, evaluation_start=split, strategy_options=options)
                reports.append({"test_start_ms": split, "test_end_ms": min(split + window, end), **report})
            result = {"folds": reports}
        else:
            result = compare(db, symbols, args.timeframe, start, end, args.strategies, cfg, args.present_cohort,
                             strategy_options=options)
        print(json.dumps(result, allow_nan=False))


if __name__ == "__main__":
    main()
