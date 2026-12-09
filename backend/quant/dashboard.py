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
from backend.quant.collector import FAILURES, sync_funding, utc_ms
from backend.quant.paper import cycle, initialize, report
from backend.quant.public_api import DAY_MS, PublicAPI, TIMEFRAMES
from backend.quant.scanner import scan
from backend.quant.storage import connect
from backend.quant.strategies import STRATEGIES


def create_app(db_path, timeframe="5m", strategy="momentum", interval=60, paper_settings=None):
    db_path = db_path.resolve()
    cfg = Settings(**(paper_settings or {}))
    enabled = paper_settings is not None
    snapshot = {"timestamp": None, "rows": [], "status": "starting"}
    stop = Event()
    uri = db_path.as_uri() + "?mode=ro"

    def update():
        nonlocal snapshot
        last_funding_refresh = 0
        while not stop.is_set():
            try:
                now = utc_ms()
                with closing(sqlite3.connect(uri, uri=True, timeout=15)) as db:
                    db.execute("BEGIN")
                    rows = scan(db, now, timeframe=timeframe, strategy=strategy, settings=cfg)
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
                        cycle(db, rows, now)
                snapshot = {"timestamp": now, "rows": rows, "status": "ready"}
            except Exception as exc:
                logging.exception("Quant dashboard refresh failed")
                snapshot = {**snapshot, "status": str(exc)}
            stop.wait(interval)

    @asynccontextmanager
    async def lifespan(_app):
        nonlocal cfg
        if enabled:
            with connect(db_path) as db:
                initialize(db, paper_settings, utc_ms())
                settings, = db.execute("SELECT settings FROM quant_paper_state WHERE id=1").fetchone()
                cfg = Settings(**json.loads(settings))
        stop.clear()
        worker = Thread(target=update, daemon=True, name="quant-scanner")
        worker.start()
        try:
            yield
        finally:
            stop.set()
            worker.join(timeout=2)

    app = FastAPI(title="Bitget Quant Research", lifespan=lifespan)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])

    @app.get("/", response_class=HTMLResponse)
    def home():
        return Path(__file__).with_name("dashboard.html").read_text(encoding="utf-8")

    @app.get("/scanner")
    def scanner():
        return snapshot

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
    parser.add_argument("--settings", type=Path)
    args = parser.parse_args()
    if args.interval < 5 or not 1 <= args.port <= 65535:
        parser.error("Require --interval >= 5 and a valid port")
    options = json.loads(args.settings.read_text(encoding="utf-8")) if args.settings else {}
    app = create_app(args.db, args.timeframe, args.strategy, args.interval, options if args.paper else None)
    uvicorn.run(app, host="127.0.0.1", port=args.port)


if __name__ == "__main__":
    main()
