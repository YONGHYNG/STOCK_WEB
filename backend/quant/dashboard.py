"""Local-only research dashboard and opt-in paper loop."""

import argparse
import json
import sqlite3
from contextlib import asynccontextmanager, closing
from dataclasses import asdict
from pathlib import Path

import uvicorn
from fastapi import FastAPI, HTTPException, Request, Query
from fastapi.responses import FileResponse, HTMLResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware

from backend.config import DATA_DIR
from backend.quant.backtest import Settings
from backend.quant.collector import utc_ms
from backend.quant.paper import cycle, initialize, report, reset
from backend.quant.public_api import TIMEFRAMES
from backend.quant.research import compare
from backend.quant.funnel import PipelineSettings
from backend.quant.pipeline import MarketPipeline
from backend.quant.scanner import FORMULAS
from backend.quant.storage import connect
from backend.quant.strategies import STRATEGIES

DEFAULT_STRATEGY = "trend_pullback"
from backend.quant import aura
from backend.quant.terminal_data import account_summary, instrument, inventory, journal_page


def create_app(db_path, timeframe="5m", strategy=DEFAULT_STRATEGY, interval=None, paper_settings=None, auto_collect=False,
               remember_selection=True):
    db_path = db_path.resolve()
    cfg = Settings(**(paper_settings or {}))
    enabled = paper_settings is not None
    runtime = MarketPipeline(db_path, auto_collect=auto_collect, enabled=enabled,
                             logic=lambda: (timeframe, strategy, cfg))
    uri = db_path.as_uri() + "?mode=ro"

    @asynccontextmanager
    async def lifespan(_app):
        nonlocal cfg, strategy, timeframe
        with connect(db_path) as db:
            # The last strategy chosen on screen survives restarts unless the caller pins one explicitly.
            chosen = db.execute("SELECT strategy,timeframe FROM quant_strategy_selection WHERE id=1").fetchone()
            if remember_selection and chosen and chosen[0] in FORMULAS and chosen[1] in TIMEFRAMES:
                strategy, timeframe = chosen
            if enabled:
                initialize(db, paper_settings, utc_ms())
                settings, = db.execute("SELECT settings FROM quant_paper_state WHERE id=1").fetchone()
                cfg = Settings(**json.loads(settings))
            if interval is not None:
                runtime.options = PipelineSettings(analysis_seconds=interval, precision_seconds=interval)
            runtime.start(db)
        try:
            yield
        finally:
            await runtime.close()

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
        snapshot = runtime.public_snapshot()
        metrics = runtime.metrics()
        metrics["tradable"] = sum(row["direction"] != "WAIT" for row in snapshot["rows"])
        return {**snapshot, "timeframe": timeframe, "strategy": strategy, "formula": FORMULAS[strategy],
                "scanned_formula": FORMULAS[snapshot.get("scanned_strategy", strategy)],
                "collection": dict(runtime.collection), "websocket": websocket, "pipeline": metrics,
                "filters": {"minimum_turnover": cfg.minimum_turnover, "max_spread_bps": cfg.max_spread_bps}}

    @app.get("/paper")
    def paper():
        if not enabled:
            return {"enabled": False}
        with closing(sqlite3.connect(uri, uri=True)) as db:
            db.execute("BEGIN")
            account = report(db)
            return {"enabled": True, **account, "summary": account_summary(db, account, utc_ms())}

    @app.get("/paper/journal")
    def paper_journal(page: int = Query(0, ge=0), size: int = Query(10, ge=1, le=100),
                      symbol: str = Query("", pattern=r"^[A-Za-z0-9_\-]{0,32}$"), reason: str = Query("", max_length=32),
                      outcome: str = Query("", pattern=r"^(|win|loss)$")):
        if not enabled:
            return {"page": page, "size": size, "total": 0, "trades": [], "reasons": [], "outcome": outcome,
                    "counts": {"all": 0, "win": 0, "loss": 0}, "summary": {"trades": 0}}
        with closing(sqlite3.connect(uri, uri=True)) as db:
            db.execute("BEGIN")
            return journal_page(db, page, size, symbol, reason, outcome)

    @app.get("/terminal/model")
    def terminal_model():
        run = runtime.funnel.aura
        with closing(sqlite3.connect(db_path, timeout=15)) as db:
            aura.ensure_schema(db)
            live = aura.live_report(db, utc_ms() - 7 * 86_400_000)
            recent = [dict(zip(("symbol", "decision_ms", "horizon_ms", "prediction", "realized", "score"), row)) for row in db.execute(
                "SELECT symbol,decision_ms,horizon_ms,prediction,realized,score FROM quant_ml_predictions "
                "ORDER BY decision_ms DESC, abs(prediction) DESC LIMIT 40")]
            history = [dict(zip(("model_id", "trained_ms", "kind", "tradable"), row)) for row in db.execute(
                "SELECT model_id,trained_ms,kind,tradable FROM quant_ml_models ORDER BY model_id DESC LIMIT 10")]
        model = None if run is None else {
            "model_id": run.model_id, "trained_ms": run.trained_ms, "timeframe": run.timeframe, "horizon": run.horizon,
            "kind": run.forecaster.kind, "threshold": run.threshold, "cost": run.cost, "tradable": run.tradable,
            "policy": run.policy,
            "report": run.report}
        return {"status": runtime.model_status, "model": model, "live": live, "recent": recent, "history": history,
                "active": strategy == "aura_ml", "retrain_hours": aura.RETRAIN_HOURS, "require_edge": aura.REQUIRE_EDGE,
                "horizons": list(aura.HORIZONS),
                "forecasts": len(runtime.funnel.aura_forecasts)}

    @app.post("/terminal/model/train")
    def terminal_model_train(request: Request):
        if request.headers.get("X-Quant-Action") != "paper-control":
            raise HTTPException(403, "Missing terminal control header")
        if runtime.model_status["state"] == "training":
            raise HTTPException(409, "이미 학습 중입니다.")
        runtime.train_requested = True
        return {"queued": True}

    @app.get("/terminal/instrument")
    def terminal_instrument(symbol: str = Query(pattern=r"^[A-Z0-9_\-]{1,32}$"), frame: str = "5m"):
        if frame not in TIMEFRAMES:
            raise HTTPException(422, "Unsupported timeframe")
        with closing(sqlite3.connect(uri, uri=True)) as db:
            db.execute("BEGIN")
            result = instrument(db, symbol, frame, utc_ms())
        current = runtime.snapshot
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
            return {"tables": inventory(db), "collection": dict(runtime.collection)}

    @app.get("/terminal/strategies")
    def terminal_strategies():
        return {"rules": FORMULAS, "active": strategy, "timeframe": timeframe, "paper": enabled,
                "max_hold": cfg.hold_minutes, "stop": cfg.stop, "take": cfg.take,
                "cooldown": cfg.cooldown_minutes, "exit_on_neutral": cfg.exit_on_neutral,
                "backtest": [name for name in STRATEGIES], "default": DEFAULT_STRATEGY}

    @app.post("/terminal/strategy")
    def terminal_strategy(request: Request, name: str, frame: str):
        nonlocal strategy, timeframe
        if request.headers.get("X-Quant-Action") != "paper-control":
            raise HTTPException(403, "Missing terminal control header")
        if name not in FORMULAS or frame not in TIMEFRAMES:
            raise HTTPException(422, "Unsupported strategy or timeframe")
        strategy, timeframe = name, frame
        with closing(sqlite3.connect(db_path, timeout=15)) as db, db:
            db.execute("INSERT OR REPLACE INTO quant_strategy_selection VALUES (1,?,?,?)", (name, frame, utc_ms()))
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

    @app.post("/terminal/pipeline-settings")
    def pipeline_settings(request: Request, payload: dict):
        if request.headers.get("X-Quant-Action") != "paper-control":
            raise HTTPException(403, "Missing terminal control header")
        try:
            options = PipelineSettings(**payload)
        except (ValueError, TypeError) as exc:
            raise HTTPException(422, str(exc)) from exc
        runtime.configure(options)
        return runtime.metrics()

    @app.post("/paper/reset")
    def paper_reset(request: Request, capital: float | None = Query(None, gt=0, le=1e9)):
        nonlocal cfg
        if not enabled:
            raise HTTPException(409, "Paper mode disabled")
        if request.headers.get("X-Quant-Action") != "paper-control":
            raise HTTPException(403, "Missing paper control header")
        if runtime.held:
            raise HTTPException(409, "보유 포지션이 있습니다. 비상 정지로 먼저 정리하세요.")
        try:
            with closing(sqlite3.connect(db_path, timeout=15)) as db:
                settings = dict(paper_settings or {})
                if capital is not None:
                    settings["capital"] = capital
                account_id, cfg = reset(db, utc_ms(), settings or None)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        runtime.held = {}
        return {"archived_account": account_id, "settings": asdict(cfg)}

    @app.post("/paper/halt")
    def halt(request: Request, enabled_stop: bool = True):
        if not enabled:
            raise HTTPException(409, "Paper mode disabled")
        if request.headers.get("X-Quant-Action") != "paper-control":
            raise HTTPException(403, "Missing paper control header")
        now = utc_ms()
        rows = runtime.public_snapshot()["rows"] if enabled_stop else []
        if auto_collect:
            rows = [r for r in rows if r["timestamp"] is not None
                    and now - r["timestamp"] <= runtime.options.market_seconds*3000]
        with closing(sqlite3.connect(db_path, timeout=15)) as db:
            cycle(db, rows, now, stop=enabled_stop, missing_quote_fallback=not auto_collect)
        return {"halted": enabled_stop}

    return app


def main():
    parser = argparse.ArgumentParser(description="Run the local research dashboard")
    parser.add_argument("--db", type=Path, default=DATA_DIR / "quant_market.db")
    parser.add_argument("--timeframe", choices=TIMEFRAMES, default="5m")
    parser.add_argument("--strategy", choices=[*[s for s in STRATEGIES if s != "pair"], "aura_ml"],
                        help=f"Pin the scan strategy (default: last choice on screen, else {DEFAULT_STRATEGY})")
    parser.add_argument("--interval", type=int)
    parser.add_argument("--port", type=int, default=8010)
    parser.add_argument("--paper", action="store_true")
    parser.add_argument("--collect", action="store_true")
    parser.add_argument("--settings", type=Path)
    args = parser.parse_args()
    if (args.interval is not None and not 5 <= args.interval <= 300) or not 1 <= args.port <= 65535:
        parser.error("Require --interval in 5–300 and a valid port")
    options = json.loads(args.settings.read_text(encoding="utf-8")) if args.settings else {}
    app = create_app(args.db, args.timeframe, args.strategy or DEFAULT_STRATEGY, args.interval,
                     options if args.paper else None, auto_collect=args.collect,
                     remember_selection=args.strategy is None)
    uvicorn.run(app, host="127.0.0.1", port=args.port)


if __name__ == "__main__":
    main()
