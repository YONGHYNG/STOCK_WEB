"""Research rules produce target direction: 1, -1, 0, or NaN for absent inputs."""

import numpy as np
import pandas as pd

from backend.quant.models import direction_study, filtered_hmm_states, fit_hmm
from backend.quant.statistics import rolling_zscore


def target(long, short, valid):
    return pd.Series(np.select([long, short], [1.0, -1.0], default=0.0), index=valid.index).where(valid)


def crossovers(f, fast=10, slow=30):
    if not 1 <= fast < slow:
        raise ValueError("Require 1 <= fast < slow")
    short = f.close.rolling(fast).mean()
    long = f.close.rolling(slow).mean()
    return target(short > long, short < long, long.notna())


def volume_breakout(f, window=20, min_rvol=2):
    high, low = f.high.shift().rolling(window).max(), f.low.shift().rolling(window).min()
    return target((f.close > high) & (f.rvol20 >= min_rvol), (f.close < low) & (f.rvol20 >= min_rvol),
                  high.notna() & f.rvol20.notna())


def ema_cross(f):
    fast = f.close.ewm(span=10, adjust=False, min_periods=10).mean()
    slow = f.close.ewm(span=30, adjust=False, min_periods=30).mean()
    return target(fast > slow, fast < slow, slow.notna())


def volume_spike(f):
    return target((f.rvol20 >= 2) & (f.close > f.open), (f.rvol20 >= 2) & (f.close < f.open), f.rvol20.notna())


def mean_reversion(f, threshold=2):
    return target(f.price_z20 <= -threshold, f.price_z20 >= threshold, f.price_z20.notna())


def momentum(f, threshold=0.003):
    return target(f.roc12 > threshold, f.roc12 < -threshold, f.roc12.notna())


def vwap(f, deviation=0):
    relative = f.close / f.vwap_utc - 1
    return target(relative > deviation, relative < -deviation, f.vwap_utc.notna())


def bollinger(f, sigma=2):
    valid = f.bollinger_upper20.notna()
    return target(f.price_z20 < -sigma, f.price_z20 > sigma, valid)


def rsi_divergence(f, min_rsi_difference=0):
    # Compare successive fully confirmed pivots; the pivot in row t-1 is known at t.
    low = (f.low.shift() < f.low.shift(2)) & (f.low.shift() < f.low)
    high = (f.high.shift() > f.high.shift(2)) & (f.high.shift() > f.high)
    price, rsi = f.low.shift(), f.rsi14.shift()
    prior_low, low_rsi = price.where(low).ffill().shift(), rsi.where(low).ffill().shift()
    price = f.high.shift()
    prior_high, high_rsi = price.where(high).ffill().shift(), rsi.where(high).ffill().shift()
    return target(low & (f.low.shift() < prior_low) & (rsi - low_rsi > min_rsi_difference),
                  high & (f.high.shift() > prior_high) & (high_rsi - rsi > min_rsi_difference), rsi.notna())


def orderflow(f, imbalance=0.2):
    return target((f.observed_delta > 0) & (f.order_book_imbalance > imbalance),
                  (f.observed_delta < 0) & (f.order_book_imbalance < -imbalance),
                  f.observed_delta.notna() & f.order_book_imbalance.notna())


def open_interest(f, threshold=0.01):
    return target((f.oi_change > threshold) & (f.log_return > 0),
                  (f.oi_change > threshold) & (f.log_return < 0), f.oi_change.notna() & f.log_return.notna())


def liquidations(f, ratio=2):
    volume = f.liquidation_long + f.liquidation_short
    return target((volume > 0) & (f.liquidation_long > ratio * f.liquidation_short),
                  (volume > 0) & (f.liquidation_short > ratio * f.liquidation_long), volume.notna())


def probability(f, cost=0.0022, threshold=0.55, train_size=300, test_size=60):
    estimates, diagnostics = direction_study(f, cost=cost, train_size=train_size, test_size=test_size)
    return target((estimates.p_up >= threshold) & (estimates.expected_long > 0),
                  (estimates.p_down >= threshold) & (estimates.expected_short > 0), estimates.p_up.notna()), estimates, diagnostics


def regime_switch(f, train_size=300, block=60):
    states = pd.Series(None, index=f.index, dtype=object)
    for i in range(train_size, len(f), block):
        train = f.log_return.iloc[i-train_size:i].dropna()
        test = f.log_return.iloc[i:i+block]
        if len(train) < max(60, train_size * 5 // 6) or train.std() == 0 or test.dropna().empty:
            continue
        model = fit_hmm(train)
        likelihoods = model.monitor_.history
        if len(likelihoods) >= 2 and (not model.monitor_.converged or likelihoods[-1] < likelihoods[-2] - model.tol):
            continue
        valid = test.dropna()
        weights = filtered_hmm_states(model, pd.concat([train, valid]))[-len(valid):]
        high_vol = int(np.argmax(model.covars_.ravel()))
        states.loc[valid.index] = np.where(np.argmax(weights, axis=1) == high_vol, "high_volatility", "low_volatility")
    return momentum(f).where(states == "high_volatility", mean_reversion(f)).where(states.notna()), states


def trend_pullback(f, pullback=1.0):
    """Trade with the EMA20>EMA50>EMA200 trend after a pullback candle closes back in the trend direction."""
    ema50 = f.close.ewm(span=50, adjust=False, min_periods=50).mean()
    ema200 = f.close.ewm(span=200, adjust=False, min_periods=200).mean()
    up = (f.ema20 > ema50) & (ema50 > ema200)
    down = (f.ema20 < ema50) & (ema50 < ema200)
    signal = target(up & (f.price_z20 < -pullback) & (f.close > f.open),
                    down & (f.price_z20 > pullback) & (f.close < f.open),
                    ema200.notna() & f.ema20.notna() & f.price_z20.notna())
    # Outside a setup the rule holds (NaN) instead of requesting an exit; a reversal emits the opposite side.
    return signal.where(signal != 0)


def pair_signals(left, right, hedge_window=60, z_window=30, threshold=2):
    aligned = left.set_index("timestamp").close.to_frame("left").join(
        right.set_index("timestamp").close.rename("right"), how="inner")
    log_left, log_right = np.log(aligned.left), np.log(aligned.right)
    history = log_right.shift().rolling(hedge_window)
    beta = log_left.shift().rolling(hedge_window).cov(log_right.shift()) / history.var().where(history.var() > 0)
    spread = log_left - beta * log_right
    z = rolling_zscore(spread, z_window)
    left_signal = target(z < -threshold, z > threshold, (beta > 0) & z.notna())
    return (left.timestamp.map(left_signal), right.timestamp.map(-left_signal))


RULES = {
    "ema_cross": ema_cross, "volume_spike": volume_spike,
    "ma_cross": crossovers, "volume_breakout": volume_breakout, "mean_reversion": mean_reversion,
    "momentum": momentum, "vwap": vwap, "bollinger": bollinger, "rsi_divergence": rsi_divergence,
    "orderflow": orderflow, "open_interest": open_interest, "liquidations": liquidations,
    "trend_pullback": trend_pullback,
}
STRATEGIES = (*RULES, "pair", "probability", "regime_switch")
# Confirmed candles each rule needs before its newest value is defined (EMA200 needs about 400 to settle).
WARMUP = {"probability": 900, "regime_switch": 900, "trend_pullback": 400, "aura_ml": 210}
# Model-driven scan strategies: forecasts come from backend.quant.aura, not from a per-frame rule.
MODEL_STRATEGIES = ("aura_ml",)


def warmup(strategy):
    return WARMUP.get(strategy, 96)
