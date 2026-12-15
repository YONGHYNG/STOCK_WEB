import json
import sqlite3
from contextlib import contextmanager

from backend.config import DB_PATH
from backend.quant.public_api import DAY_MS, number

SCHEMA = """
CREATE TABLE IF NOT EXISTS contracts (
    symbol TEXT PRIMARY KEY, status TEXT NOT NULL, active INTEGER NOT NULL,
    first_seen_ms INTEGER NOT NULL, last_seen_ms INTEGER NOT NULL,
    launch_ms INTEGER, metadata TEXT NOT NULL
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS universe_changes (
    symbol TEXT NOT NULL, observed_ms INTEGER NOT NULL, status TEXT NOT NULL,
    active INTEGER NOT NULL, PRIMARY KEY (symbol, observed_ms)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS candles (
    symbol TEXT NOT NULL, timeframe TEXT NOT NULL, timestamp INTEGER NOT NULL,
    open REAL NOT NULL, high REAL NOT NULL, low REAL NOT NULL, close REAL NOT NULL,
    volume REAL NOT NULL, quote_volume REAL NOT NULL,
    PRIMARY KEY (symbol, timeframe, timestamp)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS tickers (
    symbol TEXT NOT NULL, timestamp INTEGER NOT NULL, last_price REAL,
    turnover_usdt REAL, change_24h REAL, bid REAL, ask REAL, spread_bps REAL,
    bid_size REAL, ask_size REAL, open_interest REAL, funding_rate REAL,
    PRIMARY KEY (symbol, timestamp)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS funding (
    symbol TEXT NOT NULL, timestamp INTEGER NOT NULL, rate REAL NOT NULL,
    PRIMARY KEY (symbol, timestamp)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS open_interest_history (
    symbol TEXT NOT NULL, timestamp INTEGER NOT NULL, amount_base REAL NOT NULL,
    PRIMARY KEY (symbol, timestamp)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS quant_feed_status (
    feed TEXT PRIMARY KEY, state TEXT NOT NULL, observed_ms INTEGER NOT NULL
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS quant_pipeline_settings (
    id INTEGER PRIMARY KEY CHECK(id=1), configuration TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS quant_strategy_selection (
    id INTEGER PRIMARY KEY CHECK(id=1), strategy TEXT NOT NULL, timeframe TEXT NOT NULL, updated_ms INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS fills (
    symbol TEXT NOT NULL, trade_id TEXT NOT NULL, timestamp INTEGER NOT NULL,
    side TEXT NOT NULL, price REAL NOT NULL, size_base REAL NOT NULL,
    PRIMARY KEY (symbol, trade_id)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS books (
    symbol TEXT NOT NULL, timestamp INTEGER NOT NULL, bids TEXT NOT NULL,
    asks TEXT NOT NULL, bid_size REAL NOT NULL, ask_size REAL NOT NULL,
    PRIMARY KEY (symbol, timestamp)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS liquidations (
    source TEXT NOT NULL, symbol TEXT NOT NULL, timestamp INTEGER NOT NULL,
    side TEXT NOT NULL, price REAL NOT NULL, amount REAL NOT NULL,
    PRIMARY KEY (source, symbol, timestamp, side, price, amount)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS tickers_time ON tickers(timestamp);
CREATE INDEX IF NOT EXISTS fills_time ON fills(timestamp);
CREATE INDEX IF NOT EXISTS fills_symbol_timestamp ON fills(symbol, timestamp);
CREATE INDEX IF NOT EXISTS books_time ON books(timestamp);
CREATE INDEX IF NOT EXISTS liquidations_time ON liquidations(timestamp);
CREATE VIEW IF NOT EXISTS taker_volume_1m AS
    SELECT symbol, timestamp / 60000 * 60000 AS minute_ms,
           SUM(CASE WHEN side = 'buy' THEN size_base ELSE 0 END) AS buy_base,
           SUM(CASE WHEN side = 'sell' THEN size_base ELSE 0 END) AS sell_base
    FROM fills GROUP BY symbol, minute_ms;
"""


def save_feed_status(db, feed, state, observed_ms):
    with db:
        db.execute("INSERT OR REPLACE INTO quant_feed_status VALUES (?, ?, ?)", (feed, state, observed_ms))


@contextmanager
def connect(path):
    path = path.resolve()
    if path == DB_PATH.resolve() or (DB_PATH.exists() and path.exists() and path.samefile(DB_PATH)):
        raise ValueError("Choose a separate research database")
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=15)
    try:
        if db.execute("SELECT 1 FROM sqlite_master WHERE name IN ('trades', 'paper_account')").fetchone():
            raise ValueError("Choose a separate research database")
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript(SCHEMA)
        yield db
    finally:
        db.close()


def save_universe(db, rows, observed):
    active = {}
    db.execute("BEGIN IMMEDIATE")
    with db:
        latest, = db.execute("SELECT MAX(last_seen_ms) FROM contracts").fetchone()
        if latest is not None and observed < latest:
            return {symbol: launch or 0 for symbol, launch in db.execute(
                "SELECT symbol, launch_ms FROM contracts WHERE active=1")}
        previous = {symbol: (status, enabled) for symbol, status, enabled in db.execute(
            "SELECT symbol, status, active FROM contracts")}
        for row in rows:
            symbol, status = row["symbol"], row["symbolStatus"]
            enabled = int(status == "normal")
            launch = int(row.get("launchTime") or 0)
            if enabled:
                active[symbol] = launch
            db.execute("""
                INSERT INTO contracts VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(symbol) DO UPDATE SET status=excluded.status, active=excluded.active,
                    last_seen_ms=excluded.last_seen_ms, launch_ms=excluded.launch_ms, metadata=excluded.metadata
            """, (symbol, status, enabled, observed, observed, launch if launch > 0 else None, json.dumps(row)))
            if previous.pop(symbol, None) != (status, enabled):
                db.execute("INSERT OR REPLACE INTO universe_changes VALUES (?, ?, ?, ?)",
                           (symbol, observed, status, enabled))
        for symbol, (status, _) in previous.items():
            if status != "absent":
                db.execute("UPDATE contracts SET status='absent', active=0 WHERE symbol=?", (symbol,))
                db.execute("INSERT OR REPLACE INTO universe_changes VALUES (?, ?, 'absent', 0)", (symbol, observed))
    return active


def ticker_values(row):
    bid, ask = number(row.get("bidPr")), number(row.get("askPr"))
    spread = (ask - bid) / ((ask + bid) / 2) * 10_000 if bid and ask and 0 < bid <= ask else None
    return (
        row["symbol"], int(row["ts"]), number(row.get("lastPr")), number(row.get("usdtVolume")),
        number(row.get("change24h")), bid, ask, spread, number(row.get("bidSz")),
        number(row.get("askSz")), number(row.get("holdingAmount")), number(row.get("fundingRate")),
    )


def save_tickers(db, rows, symbols):
    return persist_tickers(db, [ticker_values(row) for row in rows if row["symbol"] in symbols])


def persist_tickers(db, values):
    with db:
        db.executemany("INSERT OR REPLACE INTO tickers VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", values)
    return len(values)


def prune(db, now, retention_days):
    with db:
        for table in ("tickers", "fills", "books", "liquidations"):
            db.execute(f"DELETE FROM {table} WHERE timestamp < ?", (now - retention_days * DAY_MS,))
