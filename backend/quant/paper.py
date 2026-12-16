"""Persistent paper portfolio, deliberately isolated from order and credential code."""

import json
from dataclasses import asdict

import pandas as pd

from backend.quant.backtest import Portfolio, Position, Settings, risk_exit
from backend.quant.public_api import DAY_MS

PAPER_SCHEMA = """
CREATE TABLE IF NOT EXISTS quant_paper_state (
    id INTEGER PRIMARY KEY CHECK(id=1), settings TEXT NOT NULL, state TEXT NOT NULL,
    tickers TEXT NOT NULL, funding_through INTEGER NOT NULL, signals TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS quant_paper_trades (
    id INTEGER PRIMARY KEY, symbol TEXT NOT NULL, strategy TEXT NOT NULL,
    closed_ms INTEGER NOT NULL, pnl REAL NOT NULL, trade TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS quant_paper_closed ON quant_paper_trades(closed_ms);
"""


def initialize(db, settings, stamp):
    if settings.get("order_type", "market") != "market":
        raise ValueError("Paper trading uses observed market quotes")
    cfg = Settings(**settings)
    db.executescript(PAPER_SCHEMA)
    with db:
        db.execute("INSERT OR IGNORE INTO quant_paper_state VALUES (1, ?, ?, '{}', ?, '{}')",
                   (json.dumps(asdict(cfg)), json.dumps(asdict(Portfolio(cfg.capital))), stamp))
        saved, = db.execute("SELECT settings FROM quant_paper_state WHERE id=1").fetchone()
        # Fields added after the account was created take their defaults on both sides.
        if settings and asdict(Settings(**json.loads(saved))) != asdict(cfg):
            raise ValueError("Paper settings differ from the saved account. Use the original settings or a separate DB.")


ARCHIVE_SCHEMA = """
CREATE TABLE IF NOT EXISTS quant_paper_accounts (
    account_id INTEGER PRIMARY KEY, archived_ms INTEGER NOT NULL, settings TEXT NOT NULL, state TEXT NOT NULL,
    trades INTEGER NOT NULL, realized_pnl REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS quant_paper_trades_archive (
    account_id INTEGER NOT NULL, id INTEGER NOT NULL, symbol TEXT NOT NULL, strategy TEXT NOT NULL,
    closed_ms INTEGER NOT NULL, pnl REAL NOT NULL, trade TEXT NOT NULL, PRIMARY KEY (account_id, id)
);
"""


def reset(db, now, settings=None):
    """Archive the current account and its trades, then open a flat account. Refuses while positions are open."""
    db.executescript(ARCHIVE_SCHEMA)
    db.execute("BEGIN IMMEDIATE")
    with db:
        saved, state = db.execute("SELECT settings,state FROM quant_paper_state WHERE id=1").fetchone()
        if json.loads(state)["positions"]:
            raise ValueError("Close open positions before starting a new paper account")
        count, realized = db.execute("SELECT COUNT(*),COALESCE(SUM(pnl),0) FROM quant_paper_trades").fetchone()
        account_id = db.execute(
            "INSERT INTO quant_paper_accounts (archived_ms,settings,state,trades,realized_pnl) VALUES (?,?,?,?,?)",
            (now, saved, state, count, realized)).lastrowid
        db.execute("INSERT INTO quant_paper_trades_archive SELECT ?,id,symbol,strategy,closed_ms,pnl,trade "
                   "FROM quant_paper_trades", (account_id,))
        db.execute("DELETE FROM quant_paper_trades")
        cfg = Settings(**(settings if settings is not None else {}))
        db.execute("UPDATE quant_paper_state SET settings=?,state=?,tickers='{}',funding_through=?,signals='{}' WHERE id=1",
                   (json.dumps(asdict(cfg)), json.dumps(asdict(Portfolio(cfg.capital))), now))
    return account_id, cfg


def _load(db):
    settings, state, seen, funding_through, signals = db.execute(
        "SELECT settings,state,tickers,funding_through,signals FROM quant_paper_state WHERE id=1"
    ).fetchone()
    fields = json.loads(state)
    fields["positions"] = {s: Position(**p) for s, p in fields["positions"].items()}
    return Settings(**json.loads(settings)), Portfolio(**fields), json.loads(seen), funding_through, json.loads(signals)


def positions_open(db):
    state, = db.execute("SELECT state FROM quant_paper_state WHERE id=1").fetchone()
    return json.loads(state)["positions"]


def cycle(db, candidates, now, *, stop=None, missing_quote_fallback=True):
    """One atomic paper cycle. Replay of an observed quote never opens another position."""
    db.execute("BEGIN IMMEDIATE")
    decisions = {}
    with db:
        cfg, account, seen, through, used = _load(db)
        now = max(now, through)
        if stop is not None:
            account.halted = stop
        account.begin(now)
        # Persist event keys on positions so delayed REST settlements are applied once.
        funding_events = {}
        for symbol, p in account.positions.items():
            for stamp, rate in db.execute(
                "SELECT timestamp,rate FROM funding WHERE symbol=? AND timestamp>? AND timestamp<=?",
                (symbol, max(p.opened, through - 3 * DAY_MS), now),
            ):
                event = f"{symbol}:{p.opened}:{stamp}"
                funding_events[event] = (symbol, rate)
        settled = used.setdefault("_funding", {})
        for key, (symbol, rate) in funding_events.items():
            if key not in settled:
                account.settle(symbol, rate)
                settled[key] = now
        used["_funding"] = {key: value for key, value in settled.items() if now - value <= 4 * DAY_MS}

        def correlation(left, right):
            series = []
            for symbol in (left, right):
                rows = db.execute("""
                    SELECT timestamp,close FROM candles WHERE symbol=? AND timeframe='5m' AND timestamp<=?
                    ORDER BY timestamp DESC LIMIT 61
                """, (symbol, now - 300_000)).fetchall()
                close = pd.Series(dict(rows), dtype=float).sort_index()
                series.append(close.pct_change().where(close.index.to_series().diff() == 300_000))
            pair = pd.concat(series, axis=1).dropna()
            return float(pair.iloc[:, 0].corr(pair.iloc[:, 1])) if len(pair) >= 20 and (pair.std() > 0).all() else 0

        candidates = list(candidates)
        scanned = {row["symbol"] for row in candidates}
        for s in account.positions.keys() - scanned if missing_quote_fallback else ():
            ticker = db.execute(
                "SELECT timestamp,last_price,bid,ask,spread_bps FROM tickers "
                "WHERE symbol=? AND timestamp<=? ORDER BY timestamp DESC LIMIT 1", (s, now)
            ).fetchone()
            if ticker:
                ts, price, bid, ask, spread = ticker
                candidates.append(dict(symbol=s, timestamp=ts, price=price, bid=bid, ask=ask, spread_bps=spread,
                                       reason="unlisted", direction="WAIT"))
        fresh = []
        for row in candidates:
            s, ts, price = row["symbol"], row["timestamp"], row["price"]
            same_quote = ts == seen.get(s, 0) and stop is True and s in account.positions
            if not price or not ts or now - ts > 900_000 or (ts <= seen.get(s, 0) and not same_quote) or ts > now:
                if row["direction"] != "WAIT":
                    decisions[s] = "held" if s in account.positions else "awaiting_quote"
                continue
            account.marks[s] = price
            fresh.append(row)
        daily_locked = account.check_daily_limit(cfg)
        for row in fresh:
            s, ts, price = row["symbol"], row["timestamp"], row["price"]
            seen[s] = ts
            direction = row.get("management_direction", row["direction"]) if s in account.positions else row["direction"]
            side = {"LONG": 1, "SHORT": -1}.get(direction, 0)
            bid, ask = row.get("bid"), row.get("ask")
            if not bid or not ask or not 0 < bid <= ask:
                if side:
                    decisions[s] = "invalid_quote"
                continue
            quote = (bid + ask) / 2
            spread = (ask - bid) / quote * 10_000
            if s in account.positions:
                p = account.positions[s]
                exit_at = risk_exit(p, quote, quote, quote, cfg)
                # Horizon-planned positions (AURA) are evaluated as held for the whole forecast horizon, so a
                # later forecast does not close them early; stop, take, emergency and the horizon still do.
                exit_signal = not p.hold_minutes and row.get("strategy") == p.strategy and (side == -p.side or (
                    cfg.exit_on_neutral and not side and row["reason"] == "entry conditions unmet"))
                reason = (exit_at[1] if exit_at else "emergency" if account.halted else "unlisted"
                          if row["reason"] == "unlisted" else "daily_loss" if daily_locked else "timeout"
                          if ts - p.opened >= (p.hold_minutes or cfg.hold_minutes) * 60_000 else "signal" if exit_signal else None)
                if reason:
                    account.close(s, quote, ts, reason, cfg, spread)
                    decisions[s] = "closed"
                else:
                    decisions[s] = "held"
                continue
            if (side and row.get("available_ms") and ts >= row["available_ms"]
                    and row["available_ms"] > used.get(s, 0) and spread <= cfg.max_spread_bps):
                notional_cap = (row["turnover"] or 0) / 288
                decisions[s] = account.enter(s, side, quote, notional_cap, ts, cfg, row["strategy"],
                                             spread_bps=spread, correlation=correlation,
                                             hold_minutes=row.get("hold_minutes") or 0,
                                             size_scale=row.get("size_scale") or 1.0)
                if s in account.positions:
                    used[s] = row["available_ms"]
            elif side:
                decisions[s] = ("spread_limit" if spread > cfg.max_spread_bps else "already_used"
                                if row.get("available_ms", 0) and row["available_ms"] <= used.get(s, 0)
                                else "awaiting_quote")
        db.executemany("INSERT INTO quant_paper_trades (symbol,strategy,closed_ms,pnl,trade) VALUES (?,?,?,?,?)",
                       ((t["symbol"], t["strategy"], t["closed"], t["pnl"], json.dumps(t)) for t in account.trades))
        account.trades.clear()
        db.execute("UPDATE quant_paper_state SET state=?,tickers=?,funding_through=?,signals=? WHERE id=1",
                   (json.dumps(asdict(account)), json.dumps(seen), now, json.dumps(used)))
    return decisions


def report(db):
    cfg, account, _, _, _ = _load(db)
    groups = {}
    for key, expression in {
        "day": "strftime('%Y-%m-%d',closed_ms / 1000,'unixepoch')",
        "week": "date(closed_ms / 1000,'unixepoch','-6 days','weekday 1')",
        "month": "strftime('%Y-%m',closed_ms / 1000,'unixepoch')",
        "strategy": "strategy",
    }.items():
        groups[key] = [dict(period=period, pnl=pnl, trades=count, return_on_initial=pnl / cfg.capital)
                       for period, pnl, count in db.execute(
                           f"SELECT {expression},SUM(pnl),COUNT(*) FROM quant_paper_trades GROUP BY 1 ORDER BY 1")]
    journal = [json.loads(row) for row, in db.execute("SELECT trade FROM quant_paper_trades ORDER BY id DESC LIMIT 100")]
    realized, = db.execute("SELECT COALESCE(SUM(pnl),0) FROM quant_paper_trades").fetchone()
    positions = {}
    for symbol, position in account.positions.items():
        mark = account.marks.get(symbol, position.price)
        positions[symbol] = {**asdict(position), "mark": mark,
                             "unrealized": position.side * position.qty * (mark - position.price)}
    return {"equity": account.equity(), "cash": account.cash, "halted": account.halted,
            "net_pnl": account.equity() - cfg.capital, "realized_pnl": realized,
            "unrealized_pnl": account.equity() - account.cash,
            "daily_locked": account.daily_locked, "day_equity": account.day_equity, "settings": asdict(cfg),
            "positions": positions, "pnl": groups, "journal": journal}
