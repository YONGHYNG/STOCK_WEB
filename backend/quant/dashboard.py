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
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware

from backend.config import DATA_DIR
from backend.quant.backtest import Settings
from backend.quant.collector import FAILURES, collect, sync_funding, utc_ms
from backend.quant.paper import cycle, initialize, report
from backend.quant.public_api import DAY_MS, PublicAPI, TIMEFRAMES
from backend.quant.scanner import FORMULAS, scan
from backend.quant.storage import connect, prune
from backend.quant.strategies import STRATEGIES


def create_app(db_path, timeframe="5m", strategy="momentum", interval=60, paper_settings=None, auto_collect=False):
    db_path = db_path.resolve()
    cfg = Settings(**(paper_settings or {}))
    enabled = paper_settings is not None
    snapshot = {"timestamp": None, "rows": [], "status": "starting"}
    stop = Event()
    uri = db_path.as_uri() + "?mode=ro"

    def collect_market(candles):
        next_prune = 0
        while not stop.is_set():
            try:
                with connect(db_path) as db, requests.Session() as session:
                    history_days = 4 if strategy in {"probability", "regime_switch"} else 1
                    collect(PublicAPI(session), db, set(), [timeframe] if candles else [], history_days,
                            recent=True, prioritize_turnover=candles)
                    now = utc_ms()
                    if not candles and now >= next_prune:
                        prune(db, now, 3)
                        next_prune = now + 3_600_000
            except Exception:
                logging.exception("Public market refresh failed")
            stop.wait(60)

    def update():
        nonlocal snapshot
        last_funding_refresh = 0
        while not stop.is_set():
            try:
                now = utc_ms()
                with closing(sqlite3.connect(uri, uri=True, timeout=15)) as db:
                    db.execute("BEGIN")
                    rows = scan(db, now, timeframe=timeframe, strategy=strategy, settings=cfg)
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
                        decisions = cycle(db, rows, now)
                snapshot = {"timestamp": now, "rows": rows, "status": "ready", "decisions": decisions}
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

    @app.get("/scanner")
    def scanner():
        return {**snapshot, "timeframe": timeframe, "strategy": strategy, "formula": FORMULAS[strategy],
                "filters": {"minimum_turnover": cfg.minimum_turnover, "max_spread_bps": cfg.max_spread_bps}}

    @app.get("/paper")
    def paper():
        if not enabled:
            return {"enabled": False}
        with closing(sqlite3.connect(uri, uri=True)) as db:
            db.execute("BEGIN")
            return {"enabled": True, **report(db)}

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
