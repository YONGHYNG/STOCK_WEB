import logging
import time

import requests

from backend.quant.public_api import DAY_MS, TIMEFRAMES, number
from backend.quant.storage import save_tickers, save_universe

FAILURES = (requests.RequestException, RuntimeError, ValueError, KeyError, IndexError, TypeError)
PAGE_BARS = 180


def utc_ms():
    return time.time_ns() // 1_000_000


def discover(api, db):
    return save_universe(db, api.contracts(), utc_ms())


def sync_candles(api, db, symbol, timeframe, since, until, *, recent=False):
    step = TIMEFRAMES[timeframe]
    end = until // step * step
    start = since // step * step
    if recent:
        latest, = db.execute(
            "SELECT MAX(timestamp) FROM candles WHERE symbol=? AND timeframe=? AND timestamp<?",
            (symbol, timeframe, end),
        ).fetchone()
        if latest is not None:
            if latest == end - step:
                return 0
            start = min(latest - step, end - step)
    missing = 0
    # Fixed UTC windows make repeated backfills skip complete pages even as the end moves.
    width = step * PAGE_BARS
    while start < end:
        stop = min(end, (start // width + 1) * width)
        expected = (stop - start) // step
        key = (symbol, timeframe, start, stop)
        count_sql = "SELECT COUNT(*) FROM candles WHERE symbol=? AND timeframe=? AND timestamp>=? AND timestamp<?"
        if not recent and db.execute(count_sql, key).fetchone()[0] == expected:
            start = stop
            continue
        values = []
        for row in api.candles(symbol, timeframe, start, stop):
            ts = int(row[0])
            if start <= ts < stop and ts % step == 0:
                ohlcv = tuple(number(value) for value in row[1:7])
                if len(ohlcv) != 6 or None in ohlcv:
                    raise ValueError(f"Incomplete candle {symbol} {timeframe} {ts}")
                values.append((symbol, timeframe, ts, *ohlcv))
        with db:
            db.executemany("INSERT OR REPLACE INTO candles VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", values)
        missing += expected - db.execute(count_sql, key).fetchone()[0]
        start = stop
    if missing:
        logging.warning("%s %s: %s missing candles in requested windows", symbol, timeframe, missing)
    return missing


def sync_funding(api, db, symbol, since):
    for page in range(1, 101):
        rows = api.uta("history-fund-rate", category="USDT-FUTURES", symbol=symbol,
                       cursor=page, limit=100)["resultList"]
        values = [(symbol, int(row["fundingRateTimestamp"]), number(row["fundingRate"])) for row in rows]
        with db:
            db.executemany("INSERT OR REPLACE INTO funding VALUES (?, ?, ?)",
                           (row for row in values if row[1] >= since))
        if len(rows) < 100 or min(row[1] for row in values) <= since:
            break


def sync_derivatives(api, db, symbol, since):
    sync_funding(api, db, symbol, since)
    rows = api.uta("open-interest-history", symbol=symbol, period="5m")["list"]
    values = [(symbol, int(row["timestamp"]), number(row["openInterest"]))
              for row in rows if row["symbol"] == symbol and int(row["timestamp"]) >= since]
    with db:
        db.executemany("INSERT OR REPLACE INTO open_interest_history VALUES (?, ?, ?)", values)


def sync_liquidations(api, db, symbols, pages, since):
    cursor = None
    seen = set()
    for _ in range(pages):
        params = {"category": "USDT-FUTURES", "limit": 100}
        if cursor:
            params["cursor"] = cursor
        result = api.uta("liquidations", **params)
        values = [("rest_base", row["symbol"], int(row["ts"]), row["side"], number(row["price"]),
                   number(row["amount"])) for row in result["list"]
                  if row["symbol"] in symbols and int(row["ts"]) >= since]
        with db:
            db.executemany("INSERT OR IGNORE INTO liquidations VALUES (?, ?, ?, ?, ?, ?)", values)
        cursor = result.get("cursor")
        if not result["list"] or not cursor or cursor in seen:
            break
        seen.add(cursor)


def sync_fills(api, db, symbol, since, until, pages):
    end = until
    cursor = None
    for _ in range(pages):
        if end <= since:
            return
        start = max(since, end - 7 * DAY_MS)
        params = {"symbol": symbol, "startTime": start, "endTime": end, "limit": 1000}
        if cursor is not None:
            params["idLessThan"] = cursor
        rows = api.classic("fills-history", **params)
        values = [(symbol, row["tradeId"], int(row["ts"]), row["side"].lower(),
                   number(row["price"]), number(row["size"]))
                  for row in rows if row["symbol"] == symbol and start <= int(row["ts"]) < end]
        with db:
            db.executemany("INSERT OR IGNORE INTO fills VALUES (?, ?, ?, ?, ?, ?)", values)
        if len(rows) < 1000:
            end, cursor = start, None
        else:
            next_cursor = rows[-1]["tradeId"]
            if cursor is not None and int(next_cursor) >= int(cursor):
                raise RuntimeError(f"Trade history cursor stopped progressing for {symbol}")
            cursor = next_cursor
    if end > since:
        logging.info("%s trade history reached the configured page budget", symbol)


def collect(api, db, requested, timeframes, days, *, recent=False, derivatives=False,
            liquidation_pages=0, fill_pages=0, retention_days=3, prioritize_turnover=False, primary_frame=None):
    active = discover(api, db)
    if requested:
        unknown = requested - active.keys()
        if unknown:
            raise ValueError(f"Inactive or unknown symbols: {', '.join(sorted(unknown))}")
        active = {symbol: active[symbol] for symbol in sorted(requested)}
    until = utc_ms()
    since = until - days * DAY_MS
    failures = 0
    try:
        tickers = api.classic("tickers")
        count = save_tickers(db, tickers, active)
        if prioritize_turnover:
            turnover = {row["symbol"]: number(row.get("usdtVolume")) or 0 for row in tickers}
            active = dict(sorted(active.items(), key=lambda item: (-turnover.get(item[0], 0), item[0])))
        logging.info("Active collection universe: %s, ticker rows: %s", len(active), count)
        if count < len(active):
            logging.warning("Some active contracts have no ticker")
    except FAILURES:
        failures += 1
        logging.exception("Ticker collection failed")
    for symbol, launch in active.items():
        candle_until = utc_ms() if recent else until
        for timeframe in timeframes:
            try:
                history = days * DAY_MS
                if primary_frame and timeframe != primary_frame:
                    history = min(history, 120 * TIMEFRAMES[timeframe])
                sync_candles(api, db, symbol, timeframe, max(candle_until - history, launch), candle_until, recent=recent)
            except FAILURES:
                failures += 1
                logging.exception("Candle collection failed for %s %s", symbol, timeframe)
        if derivatives:
            try:
                sync_derivatives(api, db, symbol, since)
            except FAILURES:
                failures += 1
                logging.exception("Derivative history collection failed for %s", symbol)
        if fill_pages:
            try:
                fill_since = max(since, launch, until - min(retention_days, 89) * DAY_MS)
                sync_fills(api, db, symbol, fill_since, until, fill_pages)
            except FAILURES:
                failures += 1
                logging.exception("Trade history collection failed for %s", symbol)
    if liquidation_pages:
        try:
            sync_liquidations(api, db, active, liquidation_pages, since)
        except FAILURES:
            failures += 1
            logging.exception("Liquidation history collection failed")
    return failures
