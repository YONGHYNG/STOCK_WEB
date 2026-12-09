"""Causal, single-symbol feature calculation over confirmed UTC candles."""

import argparse
import sqlite3
from contextlib import closing
from pathlib import Path

import pandas as pd

from backend.config import DATA_DIR
from backend.indicator.core import atr, ema, macd
from backend.quant.collector import utc_ms
from backend.quant.public_api import DAY_MS, TIMEFRAMES
from backend.quant.statistics import log_returns, rolling_zscore


def candle_indicators(frame: pd.DataFrame) -> pd.DataFrame:
    """Compute features on one consecutive, ascending run of candles."""
    out = frame.copy()
    close, volume = out["close"], out["volume"]
    avg = close.rolling(20).mean()
    sigma = close.rolling(20).std(ddof=0)
    out["sma20"] = avg
    out["ema20"] = ema(close, 20).where(close.expanding().count() >= 20)
    delta = close.diff()
    gain = delta.clip(lower=0).rolling(14).mean()
    loss = -delta.clip(upper=0).rolling(14).mean()
    movement = gain + loss
    out["rsi14"] = (100 * gain / movement.where(movement > 0)).mask(movement == 0, 50)
    line, signal, hist = macd(close)
    out["macd"] = line.where(line.expanding().count() >= 26)
    out["macd_signal"] = signal.where(signal.expanding().count() >= 34)
    out["macd_hist"] = hist.where(hist.expanding().count() >= 34)
    out["bollinger_upper20"] = avg + 2 * sigma
    out["bollinger_lower20"] = avg - 2 * sigma
    out["atr14"] = atr(out, 14)
    session = out["timestamp"] // DAY_MS
    cumulative_volume = volume.groupby(session).cumsum()
    vwap = out["quote_volume"].groupby(session).cumsum() / cumulative_volume.where(cumulative_volume > 0)
    from_midnight = out["timestamp"].groupby(session).transform("first") % DAY_MS == 0
    out["vwap_utc"] = vwap.where(from_midnight)
    previous_close = close.shift(12)
    out["roc12"] = close / previous_close.where(previous_close > 0) - 1
    prior_volume = volume.shift().rolling(20).mean()
    out["rvol20"] = volume / prior_volume.where(prior_volume > 0)
    out["volume_z20"] = rolling_zscore(volume, 20)
    out["price_z20"] = rolling_zscore(close, 20)
    out["log_return"] = log_returns(close)
    return out


def _observations(db, table, columns, symbol, start, end):
    # Table and column names are literals supplied by load_features.
    return pd.read_sql_query(
        f"SELECT {columns} FROM {table} WHERE symbol=? AND timestamp>=? AND timestamp<? ORDER BY timestamp",
        db, params=(symbol, start, end),
    )


def _join_observations(frame, observations, step):
    observations = observations.astype({column: "int64" if column == "timestamp" else "float64"
                                        for column in observations.columns})
    return pd.merge_asof(
        frame, observations.rename(columns={"timestamp": "observed_ms"}),
        left_on="available_ms", right_on="observed_ms", allow_exact_matches=False,
        direction="backward", tolerance=step,
    ).drop(columns="observed_ms")


def _relative_change(values):
    previous = values.shift()
    return (values - previous) / previous.abs().where(previous != 0)


def load_features(db: sqlite3.Connection, symbol: str, timeframe: str, start_ms: int, end_ms: int):
    """Read features for candle opens in [start_ms, end_ms), only once candles close."""
    if start_ms >= end_ms:
        raise ValueError("start_ms must precede end_ms")
    step = TIMEFRAMES[timeframe]
    start = (start_ms - 34 * step) // DAY_MS * DAY_MS
    end = end_ms // step * step
    candles = pd.read_sql_query(
        "SELECT timestamp, open, high, low, close, volume, quote_volume FROM candles "
        "WHERE symbol=? AND timeframe=? AND timestamp>=? AND timestamp<? ORDER BY timestamp",
        db, params=(symbol, timeframe, start, end),
    )
    candles = candles.astype({
        "timestamp": "int64", "open": "float64", "high": "float64", "low": "float64",
        "close": "float64", "volume": "float64", "quote_volume": "float64",
    })
    runs = candles["timestamp"].diff().ne(step).cumsum()
    parts = [candle_indicators(run) for _, run in candles.groupby(runs)]
    frame = pd.concat(parts, ignore_index=True) if parts else candle_indicators(candles)
    frame["available_ms"] = frame["timestamp"] + step

    books = _observations(db, "books", "timestamp, bid_size, ask_size", symbol, start, end)
    depth = books["bid_size"] + books["ask_size"]
    books["order_book_imbalance"] = (books["bid_size"] - books["ask_size"]) / depth.where(depth > 0)
    frame = _join_observations(frame, books[["timestamp", "order_book_imbalance"]], step)
    tickers = _observations(db, "tickers", "timestamp, open_interest, funding_rate, spread_bps, turnover_usdt",
                            symbol, start, end)
    frame = _join_observations(frame, tickers, step)
    consecutive = frame["timestamp"].diff().eq(step)
    frame["oi_change"] = _relative_change(frame["open_interest"]).where(consecutive)
    frame["funding_change"] = _relative_change(frame["funding_rate"]).where(consecutive)

    flow = pd.read_sql_query(
        "SELECT timestamp / ? * ? AS timestamp, SUM(CASE side WHEN 'buy' THEN size_base "
        "WHEN 'sell' THEN -size_base END) AS observed_delta, COUNT(*) AS observed_fills "
        "FROM fills WHERE symbol=? AND timestamp>=? AND timestamp<? AND side IN ('buy','sell') "
        "GROUP BY 1 ORDER BY 1",
        db, params=(step, step, symbol, start, end),
    ).astype({"timestamp": "int64", "observed_delta": "float64", "observed_fills": "Int64"})
    flow["cvd_observed_utc"] = flow["observed_delta"].groupby(flow["timestamp"] // DAY_MS).cumsum()
    frame = frame.merge(flow, on="timestamp", how="left", sort=False)
    frame.insert(0, "symbol", symbol)
    frame.insert(1, "timeframe", timeframe)
    return frame.loc[frame["timestamp"] >= start_ms].reset_index(drop=True)


def main():
    parser = argparse.ArgumentParser(description="Read causal research indicators as JSON Lines")
    parser.add_argument("symbol")
    parser.add_argument("--db", type=Path, default=DATA_DIR / "quant_market.db")
    parser.add_argument("--timeframe", choices=TIMEFRAMES, default="5m")
    parser.add_argument("--days", type=int, choices=range(1, 91), default=1, metavar="1..90")
    parser.add_argument("--limit", type=int, default=10)
    args = parser.parse_args()
    if args.limit < 1:
        parser.error("--limit must be positive")
    now = utc_ms()
    uri = args.db.resolve().as_uri() + "?mode=ro"
    try:
        with closing(sqlite3.connect(uri, uri=True)) as db:
            db.execute("BEGIN")
            frame = load_features(db, args.symbol.upper(), args.timeframe, now - args.days * DAY_MS, now)
    except sqlite3.Error as exc:
        parser.exit(1, f"{exc}\n")
    if frame.empty:
        parser.exit(1, "No confirmed candles in the requested range\n")
    print(frame.tail(args.limit).to_json(orient="records", lines=True))


if __name__ == "__main__":
    main()
