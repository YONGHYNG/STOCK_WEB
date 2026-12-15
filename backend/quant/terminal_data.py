"""Read models for the terminal. They use the existing research calculations."""

import json

import numpy as np
import pandas as pd

from backend.quant.features import load_features
from backend.quant.models import fit_ou, garch_volatility, linear_regression
from backend.quant.public_api import DAY_MS, TIMEFRAMES
from backend.quant.statistics import autocorrelations, conditional_probability, describe


def enrich_changes(db, rows, now):
    active = {row["symbol"]: row for row in rows}
    for timeframe, step in TIMEFRAMES.items():
        end = now // step * step
        for symbol, opened, open_price, close in db.execute(
            "SELECT c.symbol,c.timestamp,c.open,c.close FROM contracts u CROSS JOIN candles c "
            "WHERE u.active=1 AND c.symbol=u.symbol AND c.timeframe=? AND c.timestamp=?",
            (timeframe, end - step),
        ):
            if symbol in active and open_price > 0:
                active[symbol].setdefault("changes", {})[timeframe] = close / open_price - 1


def instrument(db, symbol, timeframe, now):
    step = TIMEFRAMES[timeframe]
    frame = load_features(db, symbol, timeframe, now - step * 180, now)
    columns = ["timestamp", "open", "high", "low", "close", "volume", "ema20", "vwap_utc", "rsi14",
               "macd", "macd_signal", "macd_hist", "cvd_observed_utc", "open_interest", "funding_rate",
               "order_book_imbalance", "log_return", "price_z20", "atr14"]
    selected = frame[columns]
    book = db.execute(
        "SELECT timestamp,bids,asks FROM books WHERE symbol=? AND timestamp<=? ORDER BY timestamp DESC LIMIT 1",
        (symbol, now),
    ).fetchone()
    returns = frame.log_return
    count = int(returns.count())
    diagnostics = []
    if count:
        sample = describe(returns)
        positive = returns.gt(0).where(returns.notna())
        conditional, observations = conditional_probability(positive, positive.shift())
        values = {"log_return": sample["mean"], "distribution": {"mean": sample["mean"], "std": sample["std"]},
                  "autocorrelation": autocorrelations(returns, min(3, count-2)).to_dict() if count > 2 else None,
                  "conditional": {"P(rₜ>0 | rₜ₋₁>0)": conditional} if observations else None,
                  "zscore": frame.price_z20.iloc[-1]}
        for name, value in values.items():
            value = json.loads(pd.Series([value]).to_json(orient="values"))[0]
            diagnostics.append({"name": name, "value": value, "samples": observations if name == "conditional" else count,
                                "from": int(frame.timestamp.iloc[0]),
                                "to": int(frame.available_ms.iloc[-1]), "calculated_at": now})
        diagnostics.extend(fitted_statistics(db, frame, symbol, timeframe, now))
    return {"symbol": symbol, "timeframe": timeframe, "candles": json.loads(selected.to_json(orient="records")),
            "book": {"timestamp": book[0], "bids": json.loads(book[1]), "asks": json.loads(book[2])} if book else None,
            "statistics": diagnostics, "predictions": []}


def fitted_statistics(db, frame, symbol, timeframe, now):
    rows = []
    returns = frame.set_index("timestamp").log_return
    step = TIMEFRAMES[timeframe]

    def add(name, value, sample):
        rows.append({"name": name, "value": json.loads(pd.Series([value]).to_json(orient="values"))[0],
                     "samples": len(sample), "from": int(sample.index[0]), "to": int(sample.index[-1]) + step,
                     "calculated_at": now})

    paired = pd.concat([returns.shift().rename("previous"), returns.rename("current")], axis=1).dropna()
    if len(paired) >= 20 and (paired.std() > 0).all():
        model = linear_regression(paired[["previous"]], paired["current"])
        add("regression", {"기울기": model.coef_[0], "절편": model.intercept_,
                           "표본 내 R²": model.score(paired[["previous"]], paired["current"])}, paired)
    benchmark = db.execute("""
        SELECT u.symbol FROM contracts u JOIN tickers t ON t.symbol=u.symbol AND t.timestamp=(
          SELECT MAX(timestamp) FROM tickers WHERE symbol=u.symbol AND timestamp<=?
        ) WHERE u.active=1 AND u.symbol<>? AND t.turnover_usdt>0 ORDER BY t.turnover_usdt DESC,u.symbol LIMIT 1
    """, (now, symbol)).fetchone()
    if benchmark:
        close = pd.read_sql_query(
            "SELECT timestamp,close FROM candles WHERE symbol=? AND timeframe=? AND timestamp>=? AND timestamp<=? ORDER BY timestamp",
            db, params=(benchmark[0], timeframe, int(returns.index[0]), int(returns.index[-1])),
        ).set_index("timestamp").close.astype(float)
        log_values = np.log(close.where(close>0))
        comparison = log_values.diff().where(log_values.index.to_series().diff().eq(step))
        matched = pd.concat([returns.rename("symbol"),comparison.rename("benchmark")],axis=1).dropna()
        if len(matched) >= 20 and (matched.std() > 0).all():
            add("correlation", {benchmark[0]: matched.symbol.corr(matched.benchmark)}, matched)
    recent_runs = returns.isna().cumsum()
    run = returns.loc[recent_runs == recent_runs.iloc[-1]].dropna()
    if len(run) >= 30:
        close = frame.set_index("timestamp").close.reindex(run.index)
        try:
            result = fit_ou(np.log(close))
            add("mean_reversion", {"회귀 속도": result["speed"], "반감기(봉)": result["half_life"]}, run)
        except ValueError:
            add("mean_reversion", None, run)
    if len(run) >= 100 and run.std() > 0:
        try:
            add("volatility", {"다음 봉 σ": garch_volatility(run)[0]}, run)
        except (ValueError, ArithmeticError):
            add("volatility", None, run)
    return rows


def account_summary(db, account, now):
    start = now // DAY_MS * DAY_MS
    trades = db.execute(
        "SELECT pnl,strategy,json_extract(trade,'$.opened'),json_extract(trade,'$.entry'),"
        "json_extract(trade,'$.qty'),json_extract(trade,'$.reason'),json_extract(trade,'$.fees'),closed_ms "
        "FROM quant_paper_trades ORDER BY closed_ms,id"
    ).fetchall()
    capital = account["settings"]["capital"]
    equity = peak = capital
    drawdown = 0.0
    today_entries = sum(p["opened"] >= start for p in account["positions"].values())
    per_strategy = {}
    by_reason = {}
    curve = []
    for pnl, strategy, opened, entry, qty, reason, fees, closed in trades:
        today_entries += opened is not None and opened >= start
        equity += pnl
        peak = max(peak, equity)
        drawdown = max(drawdown, 1 - equity / peak)
        curve.append((closed, equity))
        group = by_reason.setdefault(reason or "unknown", {"reason": reason or "unknown", "trades": 0, "wins": 0,
                                                           "pnl": 0.0, "fees": 0.0})
        group["trades"] += 1
        group["wins"] += pnl > 0
        group["pnl"] += pnl
        group["fees"] += fees or 0
        summary = per_strategy.setdefault(strategy, {"equity":capital,"peak":capital,"max_drawdown":0,
            "trades":0,"wins":0,"losses":0,"win_sum":0,"loss_sum":0,"returns":0,"return_count":0})
        summary["trades"] += 1
        summary["equity"] += pnl
        summary["peak"] = max(summary["peak"],summary["equity"])
        summary["max_drawdown"] = max(summary["max_drawdown"],1-summary["equity"]/summary["peak"])
        if pnl > 0:
            summary["wins"] += 1
            summary["win_sum"] += pnl
        elif pnl < 0:
            summary["losses"] += 1
            summary["loss_sum"] -= pnl
        if entry and qty and entry*qty > 0:
            summary["returns"] += pnl/(entry*qty)
            summary["return_count"] += 1
    strategy_metrics = {}
    for strategy, summary in per_strategy.items():
        strategy_metrics[strategy] = {
            "trades": summary["trades"], "max_drawdown": summary["max_drawdown"],
            "win_rate": summary["wins"]/summary["trades"],
            "expectancy": summary["returns"]/summary["return_count"] if summary["return_count"] else None,
            "payoff_ratio": (summary["win_sum"]/summary["wins"])/(summary["loss_sum"]/summary["losses"])
            if summary["wins"] and summary["losses"] else None,
        }
    today_pnl, = db.execute("SELECT COALESCE(SUM(pnl),0) FROM quant_paper_trades WHERE closed_ms>=?", (start,)).fetchone()
    strategy_daily = [{"day": day, "strategy": strategy, "pnl": pnl} for day,strategy,pnl in db.execute(
        "SELECT strftime('%Y-%m-%d',closed_ms / 1000,'unixepoch'),strategy,SUM(pnl) "
        "FROM quant_paper_trades GROUP BY 1,2 ORDER BY 1,2")]
    stride = max(1, len(curve) // 600)
    equity_curve = [list(point) for point in curve[::stride]]
    if curve and equity_curve[-1] != list(curve[-1]):
        equity_curve.append(list(curve[-1]))
    return {"today_entries": today_entries, "today_realized": today_pnl, "closed_trades": len(trades),
            "by_reason": sorted(by_reason.values(), key=lambda g: g["pnl"]), "equity_curve": equity_curve,
            "total_fees": sum(g["fees"] for g in by_reason.values()),
            "win_rate": sum(row[0] > 0 for row in trades) / len(trades) if trades else None,
            "realized_mdd": drawdown if trades else None, "strategy_daily": strategy_daily,
            "strategy_metrics": strategy_metrics}


OUTCOMES = {"": "", "win": "pnl > 0", "loss": "pnl < 0"}


def journal_page(db, page, size, symbol="", reason="", outcome=""):
    """Closed paper trades newest first, filtered by symbol substring, exit reason and outcome (win/loss).

    `counts` gives all/win/loss totals for the symbol and reason filter so tabs can show them."""
    where, params = [], []
    if symbol:
        where.append("instr(symbol, ?) > 0")
        params.append(symbol.upper())
    if reason:
        where.append("json_extract(trade,'$.reason') = ?")
        params.append(reason)
    base = " WHERE " + " AND ".join(where) if where else ""
    every, winners, losers = db.execute(
        "SELECT COUNT(*), COALESCE(SUM(pnl>0),0), COALESCE(SUM(pnl<0),0) FROM quant_paper_trades" + base, params).fetchone()
    if OUTCOMES[outcome]:
        where.append(OUTCOMES[outcome])
    clause = " WHERE " + " AND ".join(where) if where else ""
    total, wins, pnl, fees, returns, hold = db.execute(
        "SELECT COUNT(*), COALESCE(SUM(pnl>0),0), COALESCE(SUM(pnl),0), COALESCE(SUM(json_extract(trade,'$.fees')),0), "
        "AVG(pnl / NULLIF(json_extract(trade,'$.entry')*json_extract(trade,'$.qty'),0)), "
        "AVG(closed_ms - json_extract(trade,'$.opened')) FROM quant_paper_trades" + clause, params).fetchone()
    trades = [json.loads(row) for row, in db.execute(
        "SELECT trade FROM quant_paper_trades" + clause + " ORDER BY closed_ms DESC, id DESC LIMIT ? OFFSET ?",
        (*params, size, page * size))]
    reasons = [r for r, in db.execute(
        "SELECT DISTINCT json_extract(trade,'$.reason') FROM quant_paper_trades WHERE json_extract(trade,'$.reason') IS NOT NULL ORDER BY 1")]
    return {"page": page, "size": size, "total": total, "trades": trades, "reasons": reasons, "outcome": outcome,
            "counts": {"all": every, "win": winners, "loss": losers},
            "summary": {"trades": total, "win_rate": wins / total if total else None, "pnl": pnl, "fees": fees,
                        "average_return": returns, "average_hold_ms": hold}}


def inventory(db):
    kinds = ("candles", "tickers", "fills", "books", "funding", "liquidations", "open_interest_history")
    return [{"name": table, "count": count, "latest": latest} for table in kinds
            for count, latest in db.execute(f"SELECT COUNT(*),MAX(timestamp) FROM {table}")]
