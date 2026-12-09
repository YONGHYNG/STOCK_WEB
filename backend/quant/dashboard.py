"""Local-only research dashboard and opt-in paper loop."""

import argparse
import json
import logging
import sqlite3
from contextlib import asynccontextmanager, closing
from pathlib import Path
from threading import Event, Thread

import uvicorn
import requests
from fastapi import FastAPI, HTTPException, Request, Query
from fastapi.responses import FileResponse, HTMLResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware

from backend.config import DATA_DIR
from backend.quant.backtest import Settings
from backend.quant.collector import FAILURES, collect, sync_funding, utc_ms
from backend.quant.paper import cycle, initialize, report
from backend.quant.public_api import DAY_MS, PublicAPI, TIMEFRAMES
from backend.quant.research import compare
from backend.quant.scanner import FORMULAS, scan
from backend.quant.storage import connect, prune
from backend.quant.strategies import STRATEGIES
from backend.quant.terminal_data import account_summary, enrich_changes, instrument, inventory


def create_app(db_path, timeframe="5m", strategy="momentum", interval=60, paper_settings=None, auto_collect=False):
    db_path = db_path.resolve()
    cfg = Settings(**(paper_settings or {}))
    enabled = paper_settings is not None
    snapshot = {"timestamp": None, "rows": [], "status": "starting"}
    collection = {"tickers": "starting" if auto_collect else "external", "candles": "starting" if auto_collect else "external"}
    stop = Event()
    uri = db_path.as_uri() + "?mode=ro"

    def collect_market(candles):
        next_prune = 0
        feed = "candles" if candles else "tickers"
        while not stop.is_set():
            try:
                with connect(db_path) as db, requests.Session() as session:
                    collection[feed] = "collecting"
                    frame, active = timeframe, strategy
                    history_days = 4 if active in {"probability", "regime_switch"} else 1
                    frames = [frame, *(other for other in TIMEFRAMES if other != frame)] if candles else []
                    failures = collect(PublicAPI(session), db, set(), frames, history_days,
                                       recent=True, prioritize_turnover=candles, primary_frame=frame)
                    collection[feed] = "partial" if failures else "ready"
                    now = utc_ms()
                    if not candles and now >= next_prune:
                        prune(db, now, 3)
                        next_prune = now + 3_600_000
            except Exception:
                collection[feed] = "error"
                logging.exception("Public market refresh failed")
            stop.wait(60)

    def update():
        nonlocal snapshot
        last_funding_refresh = 0
        while not stop.is_set():
            try:
                now = utc_ms()
                active, frame = strategy, timeframe
                with closing(sqlite3.connect(uri, uri=True, timeout=15)) as db:
                    db.execute("BEGIN")
                    rows = scan(db, now, timeframe=frame, strategy=active, settings=cfg)
                    enrich_changes(db, rows, now)
                decisions = {}
                if enabled and not stop.is_set():
                    with closing(sqlite3.connect(db_path, timeout=15)) as db:
                        if now - last_funding_refresh >= 300_000:
                            state, = db.execute("SELECT state FROM quant_paper_state WHERE id=1").fetchone()
                            positions = json.loads(state)["positions"]
                            with requests.Session() as session:
                                api = PublicAPI(session)
                                for symbol, position in positions.items():
                                    try:
                                        sync_funding(api, db, symbol, max(position["opened"], now - 3 * DAY_MS))
                                    except FAILURES:
                                        logging.exception("Paper funding refresh failed for %s", symbol)
                            last_funding_refresh = now
                        if (active, frame) == (strategy, timeframe):
                            decisions = cycle(db, rows, now)
                snapshot = {"timestamp": now, "rows": rows, "status": "ready", "decisions": decisions,
                            "scanned_strategy": active, "scanned_timeframe": frame}
            except Exception as exc:
                logging.exception("Quant dashboard refresh failed")
                snapshot = {**snapshot, "status": str(exc)}
            stop.wait(interval)

    @asynccontextmanager
    async def lifespan(_app):
        nonlocal cfg
        with connect(db_path) as db:
            if enabled:
                initialize(db, paper_settings, utc_ms())
                settings, = db.execute("SELECT settings FROM quant_paper_state WHERE id=1").fetchone()
                cfg = Settings(**json.loads(settings))
        stop.clear()
        workers = [Thread(target=update, daemon=True, name="quant-scanner")]
        if auto_collect:
            workers.extend(Thread(target=collect_market, args=(candles,), daemon=True,
                                  name="quant-candles" if candles else "quant-tickers") for candles in (True, False))
        for worker in workers:
            worker.start()
        try:
            yield
        finally:
            stop.set()
            for worker in workers:
                worker.join(timeout=1)

    app = FastAPI(title="Bitget Quant Research", lifespan=lifespan)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])

    @app.get("/", response_class=HTMLResponse)
    def home():
        return Path(__file__).with_name("dashboard.html").read_text(encoding="utf-8")

    @app.get("/terminal.css")
    def terminal_styles():
        return FileResponse(Path(__file__).with_name("terminal.css"), media_type="text/css", headers={"Cache-Control": "no-cache"})

    @app.get("/terminal.js")
    def terminal_script():
        return FileResponse(Path(__file__).with_name("terminal.js"), media_type="text/javascript", headers={"Cache-Control": "no-cache"})

    @app.get("/scanner")
    def scanner():
        with closing(sqlite3.connect(uri, uri=True)) as db:
            ws = db.execute("SELECT state,observed_ms FROM quant_feed_status WHERE feed='public_websocket'").fetchone()
        websocket = ("unreported" if ws is None else "stale" if utc_ms() - ws[1] > 90_000 else ws[0])
        return {**snapshot, "timeframe": timeframe, "strategy": strategy, "formula": FORMULAS[strategy],
                "scanned_formula": FORMULAS[snapshot.get("scanned_strategy", strategy)],
                "collection": dict(collection), "websocket": websocket,
                "filters": {"minimum_turnover": cfg.minimum_turnover, "max_spread_bps": cfg.max_spread_bps}}

    @app.get("/paper")
    def paper():
        if not enabled:
            return {"enabled": False}
        with closing(sqlite3.connect(uri, uri=True)) as db:
            db.execute("BEGIN")
            account = report(db)
            return {"enabled": True, **account, "summary": account_summary(db, account, utc_ms())}

    @app.get("/terminal/instrument")
    def terminal_instrument(symbol: str = Query(pattern=r"^[A-Z0-9_\-]{1,32}$"), frame: str = "5m"):
        if frame not in TIMEFRAMES:
            raise HTTPException(422, "Unsupported timeframe")
        with closing(sqlite3.connect(uri, uri=True)) as db:
            db.execute("BEGIN")
            result = instrument(db, symbol, frame, utc_ms())
        current = snapshot
        minutes = TIMEFRAMES.get(current.get("scanned_timeframe"), 0) // 60_000
        if current.get("scanned_strategy") == "probability" and minutes in {5, 10, 15, 30, 60}:
            row = next((r for r in current["rows"] if r["symbol"] == symbol and r.get("p_up") is not None), None)
            if row and utc_ms() - row["available_ms"] < minutes * 120_000:
                result["predictions"] = [{
                    "minutes": minutes, "expected_return": row["expected_return"],
                    "p_up": row["p_up"], "p_down": row["p_down"], "available_ms": row["available_ms"],
                }]
        return result

    @app.get("/terminal/data")
    def terminal_inventory():
        with closing(sqlite3.connect(uri, uri=True)) as db:
            return {"tables": inventory(db), "collection": dict(collection)}

    @app.get("/terminal/strategies")
    def terminal_strategies():
        return {"rules": FORMULAS, "active": strategy, "timeframe": timeframe, "paper": enabled,
                "max_hold": cfg.hold_minutes, "stop": cfg.stop, "take": cfg.take}

    @app.post("/terminal/strategy")
    def terminal_strategy(request: Request, name: str, frame: str):
        nonlocal strategy, timeframe
        if request.headers.get("X-Quant-Action") != "paper-control":
            raise HTTPException(403, "Missing terminal control header")
        if name not in FORMULAS or frame not in TIMEFRAMES:
            raise HTTPException(422, "Unsupported strategy or timeframe")
        strategy, timeframe = name, frame
        return {"active": strategy, "timeframe": timeframe, "effective": "next_scan"}

    @app.get("/terminal/backtest")
    def terminal_backtest(start: int, end: int, strategy_name: str, frame: str = "5m",
                          symbol: str = "ALL", capital: float = 10_000, leverage: float = 2,
                          present_cohort: bool = False):
        if start < 0 or end <= start or end > utc_ms() or frame not in TIMEFRAMES or strategy_name not in STRATEGIES:
            raise HTTPException(422, "Invalid dates, timeframe or strategy")
        try:
            settings = Settings(capital=capital, leverage=leverage)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        with closing(sqlite3.connect(uri, uri=True)) as db:
            db.execute("BEGIN")
            symbols = [r[0] for r in db.execute("SELECT symbol FROM contracts ORDER BY symbol")] if symbol == "ALL" else [
                item.strip().upper() for item in symbol.split(",") if item.strip()]
            if strategy_name == "pair" and len(symbols) != 2:
                raise HTTPException(422, "Pair requires two comma-separated symbols")
            result = compare(db, symbols, frame, start, end, [strategy_name], settings, present_cohort)
            for item in result["strategies"].values():
                if "trades" in item:
                    item["recent_trades"] = item.pop("trades")[-100:]
            return result

    @app.post("/paper/halt")
    def halt(request: Request, enabled_stop: bool = True):
        if not enabled:
            raise HTTPException(409, "Paper mode disabled")
        if request.headers.get("X-Quant-Action") != "paper-control":
            raise HTTPException(403, "Missing paper control header")
        with closing(sqlite3.connect(db_path, timeout=15)) as db:
            cycle(db, snapshot["rows"] if enabled_stop else [], utc_ms(), stop=enabled_stop)
        return {"halted": enabled_stop}

    return app


def main():
    parser = argparse.ArgumentParser(description="Run the local research dashboard")
    parser.add_argument("--db", type=Path, default=DATA_DIR / "quant_market.db")
    parser.add_argument("--timeframe", choices=TIMEFRAMES, default="5m")
    parser.add_argument("--strategy", choices=[s for s in STRATEGIES if s != "pair"], default="momentum")
    parser.add_argument("--interval", type=int, default=60)
    parser.add_argument("--port", type=int, default=8010)
    parser.add_argument("--paper", action="store_true")
    parser.add_argument("--collect", action="store_true")
    parser.add_argument("--settings", type=Path)
    args = parser.parse_args()
    if args.interval < 5 or not 1 <= args.port <= 65535:
        parser.error("Require --interval >= 5 and a valid port")
    options = json.loads(args.settings.read_text(encoding="utf-8")) if args.settings else {}
    app = create_app(args.db, args.timeframe, args.strategy, args.interval, options if args.paper else None,
                     auto_collect=args.collect)
    uvicorn.run(app, host="127.0.0.1", port=args.port)


if __name__ == "__main__":
    main()
