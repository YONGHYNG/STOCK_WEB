"""AURA-style return forecaster for USDT perpetuals.

Follows docs/V3.pdf ("Can Language Models Learn to Forecast Stock Prices"):
  * target   y = log(VWAP[t+H] / VWAP[t])                                   (eq. 1)
  * score    s(p, y) = 1[sign p = sign y] * 2 min(|p|,|y|) / (|p|+|y|+eps)    (eq. 2)
  * report   S = D * M / 100 on tasks with |y| >= 0.5 sigma_H                 (eq. 3, appendix A)
  * strict chronological split, quantitative baselines (historical median, momentum-K,
    momentum extrapolation, GBM classifier) next to the learned model.
The paper post-trains a 4B language model with SFT+PPO; here the same score is the objective for
selecting among gradient-boosted forecasters and the baselines, and for calibrating forecast scale.
Evidence mirrors the paper's tool groups: own price/volume/indicators, relative performance and
cross-sectional ranks, and market context (BTC and breadth).
"""

import json
import math
import sqlite3
import time
from dataclasses import dataclass, field

import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingClassifier, HistGradientBoostingRegressor

from backend.quant.public_api import TIMEFRAMES

EPS = 1e-9
MARKET = "BTCUSDT"
FEATURES = [
    "r1", "r3", "r6", "r12", "r24", "r48", "r96", "vol12", "vol48", "rvol", "rsi14", "z20", "natr14",
    "ema20_gap", "ema50_gap", "ema_spread", "dist_high96", "dist_low96", "vwap_gap48", "flow12",
    "mkt_r12", "mkt_r48", "breadth12", "med_r12", "med_r48", "rel_r12", "rel_r48", "beta96", "corr96",
    "rank_r12", "rank_r48", "rank_rvol", "rank_vol48", "hour_sin", "hour_cos",
]
LOOKBACK = 200  # confirmed bars needed for every feature of the newest bar


def score(p, y):
    """Per-task direction–magnitude score in [0, 1] (eq. 2). Wrong-sign and zero forecasts score 0."""
    p, y = np.asarray(p, float), np.asarray(y, float)
    direction = (np.sign(p) == np.sign(y)) & (p != 0)
    magnitude = 2 * np.minimum(np.abs(p), np.abs(y)) / (np.abs(p) + np.abs(y) + EPS)
    return np.where(direction, magnitude, 0.0)


def evaluate(p, y, sigma=None):
    """S, D, M on the 0–100 scale over |y| >= 0.5 sigma (sigma: population std of the labels)."""
    p, y = np.asarray(p, float), np.asarray(y, float)
    ok = np.isfinite(p) & np.isfinite(y)
    p, y = p[ok], y[ok]
    sigma = float(np.std(y)) if sigma is None else sigma
    mask = np.abs(y) >= 0.5 * sigma
    p, y = p[mask], y[mask]
    if not len(y):
        return {"S": None, "D": None, "M": None, "n": 0}
    d = (np.sign(p) == np.sign(y)) & (p != 0)
    m = 2 * np.minimum(np.abs(p), np.abs(y)) / (np.abs(p) + np.abs(y) + EPS)
    return {"S": float(100 * np.mean(d * m)), "D": float(100 * d.mean()),
            "M": float(100 * m[d].mean()) if d.any() else 0.0, "n": int(len(y))}


def trading(p, y, cost, threshold):
    """Net log return of trading sign(p) for H bars whenever |p| clears the threshold."""
    p, y = np.asarray(p, float), np.asarray(y, float)
    take = np.isfinite(p) & np.isfinite(y) & (np.abs(p) >= threshold)
    net = np.sign(p[take]) * y[take] - cost
    return {"trades": int(take.sum()), "mean": float(net.mean()) if take.any() else None,
            "win_rate": float((net > 0).mean()) if take.any() else None, "total": float(net.sum())}


# ── data ──────────────────────────────────────────────────────────────────────
def load_panel(db, timeframe, start, end, symbols=None, min_bars=LOOKBACK):
    """Confirmed candles per symbol on a complete time grid (missing bars stay NaN)."""
    step = TIMEFRAMES[timeframe]
    query = ("SELECT symbol,timestamp,open,high,low,close,volume,quote_volume FROM candles "
             "WHERE timeframe=? AND timestamp>=? AND timestamp<?")
    params = [timeframe, start, end]
    if symbols is not None:
        symbols = sorted(set(symbols) | {MARKET})
        query += " AND symbol IN (%s)" % ",".join("?" * len(symbols))
        params += symbols
    raw = pd.read_sql_query(query + " ORDER BY symbol,timestamp", db, params=params)
    panel = {}
    for symbol, frame in raw.groupby("symbol", sort=False):
        if len(frame) < min_bars:
            continue
        grid = np.arange(frame.timestamp.iloc[0], frame.timestamp.iloc[-1] + step, step)
        panel[symbol] = frame.set_index("timestamp").drop(columns="symbol").reindex(grid)
    return panel


def _symbol_features(f):
    close, high, low, volume, quote = f.close, f.high, f.low, f.volume, f.quote_volume
    logc = np.log(close.where(close > 0))
    r1 = logc.diff()
    out = pd.DataFrame(index=f.index)
    for k in (1, 3, 6, 12, 24, 48, 96):
        out[f"r{k}"] = logc - logc.shift(k)
    out["vol12"] = r1.rolling(12, min_periods=10).std()
    out["vol48"] = r1.rolling(48, min_periods=40).std()
    out["rvol"] = volume / volume.shift().rolling(20, min_periods=15).mean()
    delta = close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / 14, adjust=False, min_periods=14).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / 14, adjust=False, min_periods=14).mean()
    out["rsi14"] = 100 - 100 / (1 + gain / loss.where(loss > 0))
    mean20, std20 = close.rolling(20, min_periods=18).mean(), close.rolling(20, min_periods=18).std()
    out["z20"] = (close - mean20) / std20.where(std20 > 0)
    true_range = pd.concat([high - low, (high - close.shift()).abs(), (low - close.shift()).abs()], axis=1).max(axis=1)
    out["natr14"] = true_range.rolling(14, min_periods=12).mean() / close
    ema20 = close.ewm(span=20, adjust=False, min_periods=20).mean()
    ema50 = close.ewm(span=50, adjust=False, min_periods=50).mean()
    out["ema20_gap"] = close / ema20 - 1
    out["ema50_gap"] = close / ema50 - 1
    out["ema_spread"] = ema20 / ema50 - 1
    out["dist_high96"] = close / high.rolling(96, min_periods=80).max() - 1
    out["dist_low96"] = close / low.rolling(96, min_periods=80).min() - 1
    vwap48 = quote.rolling(48, min_periods=40).sum() / volume.rolling(48, min_periods=40).sum()
    out["vwap_gap48"] = close / vwap48 - 1
    signed = np.sign(close - f.open) * quote
    out["flow12"] = signed.rolling(12, min_periods=10).sum() / quote.rolling(12, min_periods=10).sum()
    out["bar_vwap"] = (quote / volume.where(volume > 0)).fillna(close)
    return out


def build(panel, horizon, *, labels=True):
    """Feature rows for every symbol and bar; `y` is the realized H-bar VWAP log return when known."""
    per = {s: _symbol_features(f) for s, f in panel.items()}
    if not per:
        return pd.DataFrame(columns=["symbol", "timestamp", *FEATURES, "y"])
    long = pd.concat(per, names=["symbol", "timestamp"]).reset_index()
    wide12 = long.pivot(index="timestamp", columns="symbol", values="r12")
    wide48 = long.pivot(index="timestamp", columns="symbol", values="r48")
    market = pd.DataFrame({"breadth12": (wide12 > 0).sum(axis=1) / wide12.notna().sum(axis=1).where(lambda n: n > 0),
                           "med_r12": wide12.median(axis=1), "med_r48": wide48.median(axis=1)})
    if MARKET in per:
        btc = per[MARKET]
        market["mkt_r12"], market["mkt_r48"] = btc.r12, btc.r48
        market["mkt_r1"] = btc.r1
    else:
        market["mkt_r12"] = market["mkt_r48"] = market["mkt_r1"] = np.nan
    long = long.merge(market, left_on="timestamp", right_index=True, how="left")
    long["rel_r12"] = long.r12 - long.mkt_r12
    long["rel_r48"] = long.r48 - long.mkt_r48
    pieces = []
    for symbol, g in long.groupby("symbol", sort=False):
        g = g.copy()
        cov = g.r1.rolling(96, min_periods=80).cov(g.mkt_r1)
        var = g.mkt_r1.rolling(96, min_periods=80).var()
        g["beta96"] = cov / var.where(var > 0)
        g["corr96"] = g.r1.rolling(96, min_periods=80).corr(g.mkt_r1)
        if labels:
            g["y"] = np.log(g.bar_vwap.shift(-horizon) / g.bar_vwap)
        pieces.append(g)
    long = pd.concat(pieces, ignore_index=True)
    for col, name in (("r12", "rank_r12"), ("r48", "rank_r48"), ("rvol", "rank_rvol"), ("vol48", "rank_vol48")):
        long[name] = long.groupby("timestamp")[col].rank(pct=True)
    hours = (long.timestamp // 3_600_000) % 24
    long["hour_sin"], long["hour_cos"] = np.sin(2 * np.pi * hours / 24), np.cos(2 * np.pi * hours / 24)
    if not labels:
        long["y"] = np.nan
    return long[["symbol", "timestamp", *FEATURES, "y"]].replace([np.inf, -np.inf], np.nan)


def size_scale(vol, vol_median, sizing):
    if sizing != "inverse_vol":
        return np.ones_like(np.asarray(vol, float))
    vol = np.asarray(vol, float)
    return np.clip(vol_median / np.where(vol > 0, vol, np.nan), 0.25, 2.0)


def policy_trading(p, y, vol, cost, policy):
    """Net log return of a trade policy on labelled rows: |p| ≥ cost·k, optional volatility cap, optional sizing.
    Weights are normalized to mean 1 over taken trades so totals compare across sizing rules."""
    p, y, vol = (np.asarray(a, float) for a in (p, y, vol))
    take = np.isfinite(p) & np.isfinite(y) & (np.abs(p) >= cost * policy["k"])
    if policy.get("vol_limit") is not None:
        take &= np.isfinite(vol) & (vol <= policy["vol_limit"])
    if policy.get("vol_floor") is not None:
        take &= np.isfinite(vol) & (vol >= policy["vol_floor"])
    if not take.any():
        return {"trades": 0, "mean": None, "win_rate": None, "total": 0.0}
    weight = np.nan_to_num(size_scale(vol[take], policy.get("vol_median") or 1, policy.get("sizing")), nan=1.0)
    weight = weight / weight.mean()
    net = np.sign(p[take]) * y[take] - cost
    return {"trades": int(take.sum()), "mean": float((weight * net).mean()), "win_rate": float((net > 0).mean()),
            "total": float((weight * net).sum())}


def search_policy(p, rows, train_vol, cost):
    """Every threshold × volatility cap × sizing on validation rows; the highest total net return wins."""
    vol_median = float(np.nanmedian(train_vol))
    best = None
    for k in THRESHOLDS:
        for low, high in VOL_BANDS:
            for sizing in SIZINGS:
                policy = {"k": k, "vol_band": [low, high], "sizing": sizing, "vol_median": vol_median,
                          "vol_floor": float(np.nanquantile(train_vol, low)) if low else None,
                          "vol_limit": float(np.nanquantile(train_vol, high)) if high else None}
                result = policy_trading(p, rows.y, rows.vol48, cost, policy)
                if result["trades"] >= MIN_TRADES and (best is None or result["total"] > best[1]["total"]):
                    best = (policy, result)
    return best or (None, None)


# ── candidates ────────────────────────────────────────────────────────────────
def best_scale(raw, y, grid=np.geomspace(0.05, 20, 60)):
    """Positive constant c maximizing mean s(c·p, y) (the paper's forecast-scale diagnostic, fitted on training data)."""
    ok = np.isfinite(raw) & np.isfinite(y)
    raw, y = raw[ok], y[ok]
    if not len(y):
        return 1.0
    scores = [score(c * raw, y).mean() for c in grid]
    return float(grid[int(np.argmax(scores))])


@dataclass
class Forecaster:
    kind: str
    horizon: int
    params: dict = field(default_factory=dict)
    model: object = None
    magnitude: object = None

    def predict(self, X):
        if self.kind == "historical_median":
            return np.full(len(X), self.params["median"])
        if self.kind == "momentum_k":
            return np.sign(X[f"r{self.params['lookback']}"].to_numpy()) * self.params["size"]
        if self.kind == "momentum_extrapolation":
            L = self.params["lookback"]
            return X[f"r{L}"].to_numpy() * self.horizon / L * self.params["scale"]
        if self.kind == "gbm_regressor":
            return self.model.predict(X[FEATURES]) * self.params["scale"]
        if self.kind == "gbm_classifier":
            prob = self.model.predict_proba(X[FEATURES])[:, 1]
            size = np.maximum(self.magnitude.predict(X[FEATURES]), 0) * self.params["scale"]
            return np.sign(prob - 0.5) * size
        raise ValueError(self.kind)


def fit_candidates(train, horizon, seed=0):
    """All forecasters fitted on the training slice only; scale constants chosen by the score on training data."""
    y = train.y.to_numpy()
    out = [Forecaster("historical_median", horizon, {"median": float(np.median(y))})]
    size = float(np.median(np.abs(y)))
    best = max((12, 24, 48, 96), key=lambda L: score(np.sign(train[f"r{L}"].to_numpy()) * size, y).mean())
    out.append(Forecaster("momentum_k", horizon, {"lookback": best, "size": size}))
    trials = []
    for L in (12, 24, 48, 96):
        raw = train[f"r{L}"].to_numpy() * horizon / L
        c = best_scale(raw, y)
        trials.append((score(c * raw, y).mean(), L, c))
    _, L, c = max(trials)
    out.append(Forecaster("momentum_extrapolation", horizon, {"lookback": L, "scale": c}))
    X = train[FEATURES]
    reg = HistGradientBoostingRegressor(max_iter=300, learning_rate=0.08, max_leaf_nodes=31, min_samples_leaf=200,
                                        l2_regularization=1.0, early_stopping=True, n_iter_no_change=15, random_state=seed)
    reg.fit(X, y)
    out.append(Forecaster("gbm_regressor", horizon, {"scale": best_scale(reg.predict(X), y)}, reg))
    cls = HistGradientBoostingClassifier(max_iter=300, learning_rate=0.08, max_leaf_nodes=31, min_samples_leaf=200,
                                         l2_regularization=1.0, early_stopping=True, n_iter_no_change=15, random_state=seed)
    cls.fit(X, (y > 0).astype(int))
    mag = HistGradientBoostingRegressor(max_iter=200, learning_rate=0.08, max_leaf_nodes=31, min_samples_leaf=200,
                                        early_stopping=True, n_iter_no_change=15, random_state=seed)
    mag.fit(X, np.abs(y))
    raw = np.sign(cls.predict_proba(X)[:, 1] - 0.5) * np.maximum(mag.predict(X), 0)
    out.append(Forecaster("gbm_classifier", horizon, {"scale": best_scale(raw, y)}, cls, mag))
    return out


def chronological_split(data, horizon, step, fractions=(0.6, 0.2, 0.2)):
    """Train / validation / test by decision time; each later slice starts after the previous labels are realized."""
    stamps = np.sort(data.timestamp.unique())
    a = stamps[int(len(stamps) * fractions[0])]
    b = stamps[int(len(stamps) * (fractions[0] + fractions[1]))]
    gap = horizon * step
    train = data[data.timestamp < a - gap]
    valid = data[(data.timestamp >= a) & (data.timestamp < b - gap)]
    test = data[data.timestamp >= b]
    return train, valid, test


# ── training, persistence and live scoring ────────────────────────────────────
SCHEMA = """
CREATE TABLE IF NOT EXISTS quant_ml_models (
    model_id INTEGER PRIMARY KEY, trained_ms INTEGER NOT NULL, timeframe TEXT NOT NULL, horizon INTEGER NOT NULL,
    kind TEXT NOT NULL, threshold REAL NOT NULL, cost REAL NOT NULL, tradable INTEGER NOT NULL,
    path TEXT NOT NULL, report TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS quant_ml_predictions (
    model_id INTEGER NOT NULL, symbol TEXT NOT NULL, decision_ms INTEGER NOT NULL, horizon_ms INTEGER NOT NULL,
    prediction REAL NOT NULL, base_vwap REAL NOT NULL, realized REAL, score REAL, resolved_ms INTEGER,
    PRIMARY KEY (model_id, symbol, decision_ms)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS quant_ml_predictions_open ON quant_ml_predictions(resolved_ms, decision_ms);
"""
DEFAULT_COST = 2 * (0.0006 + 0.0005) + 0.0005  # taker fee + slippage both ways and a typical spread
HORIZONS = (6, 12, 24)        # short-term trading: 30 min, 1 h, 2 h on 5m bars; the score picks one
HORIZON = 12
TRAIN_DAYS = 14
RETRAIN_HOURS = 3
MIN_TRADES = 50
THRESHOLDS = (1, 1.5, 2, 3, 4)  # entry |p| as multiples of the round-trip cost
# 48-bar volatility band as training quantiles (low, high): all, only the calmer 80%, only the most volatile 40%/20%
VOL_BANDS = ((None, None), (None, 0.8), (0.6, None), (0.8, None))
SIZINGS = ("equal", "inverse_vol")  # inverse_vol: size ∝ median volatility / own volatility, clipped 0.25–2
LIVE_DAYS = 3                 # scoreboard window blended into model selection
LIVE_MIN = 200                # resolved live forecasts needed before the scoreboard counts
LIVE_WEIGHT = 0.5
# Paper trading follows the forecast even when validation/test trading expectancy is not positive (user choice,
# 2026-12-15). Set True to trade only models that clear the expectancy check.
REQUIRE_EDGE = False


@dataclass
class ModelRun:
    model_id: int
    trained_ms: int
    timeframe: str
    horizon: int
    forecaster: Forecaster
    threshold: float
    cost: float
    tradable: bool
    report: dict
    policy: dict = field(default_factory=dict)


def ensure_schema(db):
    db.executescript(SCHEMA)


def liquid_symbols(panel, minimum_turnover):
    """Symbols whose last 24 hours of quote volume reach the paper account's liquidity floor (always keeps BTC)."""
    keep = {s for s, f in panel.items() if f.quote_volume.iloc[-288:].sum() >= minimum_turnover}
    return {s: f for s, f in panel.items() if s in keep or s == MARKET}


def live_scores(db, since):
    """Live S per (kind, horizon) from the scoreboard: resolved predictions of earlier models."""
    ensure_schema(db)
    rows = db.execute("SELECT m.kind,m.horizon,p.prediction,p.realized FROM quant_ml_predictions p "
                      "JOIN quant_ml_models m USING(model_id) WHERE p.realized IS NOT NULL AND p.decision_ms>=?",
                      (since,)).fetchall()
    groups = {}
    for kind, horizon, p, y in rows:
        groups.setdefault((kind, horizon), ([], []))
        groups[kind, horizon][0].append(p)
        groups[kind, horizon][1].append(y)
    return {key: evaluate(p, y) for key, (p, y) in groups.items()}


def train(db, now, *, timeframe="5m", horizons=HORIZONS, days=TRAIN_DAYS, cost=DEFAULT_COST, seed=0,
          minimum_turnover=1_000_000, progress=None):
    """For every horizon: fit candidates on the oldest 60%, score them on validation (paper eq. 2–3) and blend in the
    live scoreboard S of the same model kind and horizon when it has enough resolved forecasts. The best (kind, horizon)
    wins; its trade threshold comes from validation, test stays untouched, then it is refit on all labelled rows."""
    step = TIMEFRAMES[timeframe]
    began = time.monotonic()
    panel = load_panel(db, timeframe, now - days * 86_400_000 - LOOKBACK * step, now // step * step)
    panel = liquid_symbols(panel, minimum_turnover)
    live = live_scores(db, now - LIVE_DAYS * 86_400_000) if db.execute(
        "SELECT name FROM sqlite_master WHERE name='quant_ml_predictions'").fetchone() else {}
    rows, datasets = [], {}
    for horizon in horizons:
        data = build(panel, horizon).dropna(subset=["y", "r96"])
        if data.timestamp.nunique() < 20 * horizon:
            continue
        datasets[horizon] = data
        train_set, valid, test = chronological_split(data, horizon, step)
        if progress:
            progress(f"{len(panel)}종목 · {horizon}봉 예측 학습 {len(train_set):,}행")
        sigma_v, sigma_t = float(np.std(valid.y)), float(np.std(test.y))
        for c in fit_candidates(train_set, horizon, seed):
            pv, pt = c.predict(valid), c.predict(test)
            policy, val_trade = search_policy(pv, valid, train_set.vol48.to_numpy(), cost)
            k = policy["k"] if policy else None
            validation = evaluate(pv, valid.y, sigma_v)
            observed = live.get((c.kind, horizon))
            blended = validation["S"] or 0
            if observed and observed["n"] >= LIVE_MIN and observed["S"] is not None:
                blended = (1 - LIVE_WEIGHT) * blended + LIVE_WEIGHT * observed["S"]
            rows.append({"kind": c.kind, "horizon": horizon, "params": dict(c.params), "valid": validation,
                         "test": evaluate(pt, test.y, sigma_t), "live": observed, "selection_score": blended,
                         "threshold_multiple": k, "policy": policy, "valid_trading": val_trade,
                         "test_trading": policy_trading(pt, test.y, test.vol48, cost, policy) if policy else None,
                         "rows": {"train": len(train_set), "valid": len(valid), "test": len(test)},
                         "period": {"from": int(data.timestamp.min()), "to": int(data.timestamp.max()),
                                    "valid_from": int(valid.timestamp.min()), "test_from": int(test.timestamp.min())}})
    if not rows:
        raise ValueError("Not enough labelled history to train")
    choice = max(rows, key=lambda r: (r["selection_score"], r["horizon"] == min(horizons)))
    test_trade = choice["test_trading"]
    tradable = bool(choice["threshold_multiple"] and test_trade and test_trade["trades"] >= MIN_TRADES // 2
                    and (test_trade["mean"] or 0) > 0 and (choice["valid_trading"]["mean"] or 0) > 0)
    data = datasets[choice["horizon"]]
    final = next(c for c in fit_candidates(data, choice["horizon"], seed) if c.kind == choice["kind"])
    report = {"candidates": rows, "selected": choice["kind"], "selected_horizon": choice["horizon"],
              "rows": {**choice["rows"], "all": len(data)}, "symbols": len(panel), "period": choice["period"],
              "seconds": round(time.monotonic() - began, 1), "final_params": final.params,
              "live_weight": LIVE_WEIGHT, "live_min": LIVE_MIN, "policy": choice["policy"]}
    threshold = cost * (choice["threshold_multiple"] or max(THRESHOLDS))
    return ModelRun(0, now, timeframe, choice["horizon"], final, threshold, cost, tradable, report,
                    choice["policy"] or {"k": max(THRESHOLDS), "vol_band": [None, None], "sizing": "equal", "vol_limit": None,
                                         "vol_floor": None, "vol_median": None})


def save(db, run, directory):
    import joblib
    ensure_schema(db)
    directory.mkdir(parents=True, exist_ok=True)
    with db:
        run.model_id = db.execute(
            "INSERT INTO quant_ml_models (trained_ms,timeframe,horizon,kind,threshold,cost,tradable,path,report) "
            "VALUES (?,?,?,?,?,?,?,?,?)", (run.trained_ms, run.timeframe, run.horizon, run.forecaster.kind, run.threshold,
                                          run.cost, int(run.tradable), "", json.dumps(run.report))).lastrowid
        path = directory / f"aura-{run.model_id}.joblib"
        joblib.dump(run.forecaster, path)
        db.execute("UPDATE quant_ml_models SET path=? WHERE model_id=?", (str(path), run.model_id))
    for old, in db.execute("SELECT path FROM quant_ml_models WHERE model_id < ? AND path<>''", (run.model_id - 5,)).fetchall():
        try:
            __import__("pathlib").Path(old).unlink(missing_ok=True)
        except OSError:
            pass
    return run


def load_latest(db):
    import joblib
    from pathlib import Path
    ensure_schema(db)
    row = db.execute("SELECT model_id,trained_ms,timeframe,horizon,threshold,cost,tradable,path,report "
                     "FROM quant_ml_models ORDER BY model_id DESC LIMIT 1").fetchone()
    if not row or not Path(row[7]).exists():
        return None
    model_id, trained, timeframe, horizon, threshold, cost, tradable, path, report = row
    report = json.loads(report)
    return ModelRun(model_id, trained, timeframe, horizon, joblib.load(path), threshold, cost, bool(tradable),
                    report, report.get("policy") or {})


def hold_minutes(run):
    return run.horizon * TIMEFRAMES[run.timeframe] // 60_000


def forecast(db, run, symbols, now):
    """Forecast for the newest confirmed bar of each symbol: {symbol: (prediction, decision_ms, base_vwap)}."""
    step = TIMEFRAMES[run.timeframe]
    end = now // step * step
    panel = load_panel(db, run.timeframe, end - (LOOKBACK + 10) * step, end, symbols=symbols, min_bars=LOOKBACK // 2)
    if not panel:
        return {}
    rows = build(panel, run.horizon, labels=False)
    rows = rows[rows.timestamp == end - step]
    rows = rows[rows.symbol.isin(symbols)].dropna(subset=["r96"])
    if rows.empty:
        return {}
    predictions = run.forecaster.predict(rows)
    vwap = {s: float((f.quote_volume / f.volume).iloc[-1]) if f.volume.iloc[-1] else float(f.close.iloc[-1])
            for s, f in panel.items() if len(f) and f.index[-1] == end - step}
    return {s: (float(p), int(t), vwap.get(s), float(v) if np.isfinite(v) else None)
            for s, t, p, v in zip(rows.symbol, rows.timestamp, predictions, rows.vol48)
            if np.isfinite(p) and vwap.get(s)}


def record(db, run, forecasts):
    ensure_schema(db)
    horizon_ms = run.horizon * TIMEFRAMES[run.timeframe]
    with db:
        db.executemany("INSERT OR IGNORE INTO quant_ml_predictions (model_id,symbol,decision_ms,horizon_ms,prediction,base_vwap) "
                       "VALUES (?,?,?,?,?,?)", [(run.model_id, s, f[1], horizon_ms, f[0], f[2]) for s, f in forecasts.items()])


def resolve(db, now, timeframe="5m"):
    """Score predictions whose horizon bar is now confirmed (eq. 2 against the realized bar-VWAP log return)."""
    ensure_schema(db)
    step = TIMEFRAMES[timeframe]
    pending = db.execute("SELECT model_id,symbol,decision_ms,horizon_ms,prediction,base_vwap FROM quant_ml_predictions "
                         "WHERE resolved_ms IS NULL AND decision_ms + horizon_ms + ? <= ? LIMIT 5000", (step, now)).fetchall()
    updates = []
    for model_id, symbol, decided, horizon_ms, p, base in pending:
        bar = db.execute("SELECT volume,quote_volume,close FROM candles WHERE symbol=? AND timeframe=? AND timestamp=?",
                         (symbol, timeframe, decided + horizon_ms)).fetchone()
        if bar is None:
            if now - decided - horizon_ms > 86_400_000:
                updates.append((None, None, now, model_id, symbol, decided))
            continue
        volume, quote, close = bar
        later = quote / volume if volume else close
        y = math.log(later / base) if later and base else None
        updates.append((y, float(score([p], [y])[0]) if y is not None else None, now, model_id, symbol, decided))
    with db:
        db.executemany("UPDATE quant_ml_predictions SET realized=?,score=?,resolved_ms=? "
                       "WHERE model_id=? AND symbol=? AND decision_ms=?", updates)
    return len(updates)


def live_report(db, since):
    """Live S/D/M of recorded forecasts (paper eq. 3 with sigma from the resolved labels) and of the traded subset."""
    ensure_schema(db)
    rows = db.execute("SELECT p.prediction,p.realized,m.threshold,m.cost FROM quant_ml_predictions p "
                      "JOIN quant_ml_models m USING(model_id) WHERE p.realized IS NOT NULL AND p.decision_ms>=?",
                      (since,)).fetchall()
    pending, = db.execute("SELECT COUNT(*) FROM quant_ml_predictions WHERE resolved_ms IS NULL").fetchone()
    if not rows:
        return {"all": evaluate([], []), "resolved": 0, "pending": pending, "trading": None}
    p, y, thr, cost = (np.array(col, float) for col in zip(*rows))
    take = np.abs(p) >= thr
    net = np.sign(p[take]) * y[take] - cost[take]
    return {"all": evaluate(p, y), "resolved": len(rows), "pending": pending,
            "trading": {"signals": int(take.sum()), "mean": float(net.mean()) if take.any() else None,
                        "win_rate": float((net > 0).mean()) if take.any() else None}}


def main():
    import argparse
    from contextlib import closing
    from pathlib import Path

    parser = argparse.ArgumentParser(description="Train and store the AURA forecaster (used by the dashboard)")
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--now", type=int, required=True)
    parser.add_argument("--minimum-turnover", type=float, default=1_000_000)
    parser.add_argument("--models", type=Path, required=True)
    args = parser.parse_args()
    with closing(sqlite3.connect(f"{args.db.resolve().as_uri()}?mode=ro", uri=True)) as db:
        run = train(db, args.now, minimum_turnover=args.minimum_turnover,
                    progress=lambda message: print("PROGRESS " + message, flush=True))
    with closing(sqlite3.connect(args.db, timeout=30)) as db:
        run = save(db, run, args.models)
    print(f"MODEL {run.model_id} {run.forecaster.kind} {run.horizon}", flush=True)


if __name__ == "__main__":
    # Run through the imported module so pickled forecasters reference backend.quant.aura.Forecaster,
    # not __main__.Forecaster (which the dashboard process could not unpickle).
    from backend.quant.aura import main as module_main
    module_main()
