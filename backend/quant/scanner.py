"""Rank current public observations and expose unavailable values explicitly."""

import math

import pandas as pd

from backend.quant.backtest import Settings
from backend.quant.public_api import TIMEFRAMES
from backend.quant.research import research_frame
from backend.quant.strategies import RULES, probability, regime_switch, warmup

FORMULAS = {
    "ema_cross": "EMA₁₀ > EMA₃₀ → LONG · EMA₁₀ < EMA₃₀ → SHORT",
    "volume_spike": "RVOL ≥ 2이면 캔들 종가−시가 방향으로 진입",
    "momentum": "ROC₁₂ = Cₜ / Cₜ₋₁₂ − 1 · +0.30% 초과 LONG · −0.30% 미만 SHORT",
    "ma_cross": "SMA₁₀ > SMA₃₀ → LONG · SMA₁₀ < SMA₃₀ → SHORT",
    "volume_breakout": "직전 20봉 고가·저가 돌파와 RVOL ≥ 2",
    "mean_reversion": "가격 Z ≤ −2 → LONG · Z ≥ +2 → SHORT",
    "vwap": "종가 > UTC VWAP → LONG · 종가 < UTC VWAP → SHORT",
    "bollinger": "가격 Z < −2 → LONG · Z > +2 → SHORT",
    "rsi_divergence": "확정 피벗 사이 가격과 RSI가 반대로 움직일 때 진입",
    "orderflow": "체결 순량 방향과 호가 잔량 불균형 ±0.20 초과 방향 일치",
    "open_interest": "OI 증가율 > 1%일 때 로그 수익률 방향으로 진입",
    "liquidations": "한쪽 청산량이 반대쪽의 2배를 넘으면 청산 방향에 역행",
    "probability": "표본 외 검증 통과 후 확률 ≥ 55% 및 순기대수익 > 0",
    "regime_switch": "HMM 고변동 → ROC 모멘텀 · 저변동 → Z-Score 평균회귀",
    "aura_ml": "AURA 방식 ML 예측 — 다음 H봉 VWAP 로그수익률 p를 예측해 |p| ≥ 진입 기준이면 sign(p) 방향 진입 · 모델은 점수 S = D·M/100으로 선택",
    "aura_ml": "AURA 방식 ML 예측 — 다음 H봉 VWAP 로그수익률 p를 예측해 |p| ≥ 진입 기준이면 sign(p) 방향 진입 · 모델은 점수 S = D·M/100으로 선택",
    "trend_pullback": "EMA₂₀ > EMA₅₀ > EMA₂₀₀ 상승추세에서 Z ≤ −1 눌림 후 양봉 → LONG · 하락추세에서 Z ≥ +1 반등 후 음봉 → SHORT",
}


def numeric(value):
    return float(value) if value is not None and pd.notna(value) and math.isfinite(value) else None


def scan(db, now, *, timeframe="5m", strategy="momentum", settings=Settings(), max_ticker_age=900_000):
    rows = db.execute("""
        SELECT c.symbol, t.timestamp, t.last_price, t.turnover_usdt, t.change_24h, t.spread_bps,
               t.open_interest, t.funding_rate, t.bid, t.ask
        FROM contracts c LEFT JOIN tickers t ON t.symbol=c.symbol AND t.timestamp=(
            SELECT MAX(timestamp) FROM tickers WHERE symbol=c.symbol AND timestamp<=?
        ) WHERE c.active=1
    """, (now,))
    result = []
    step = TIMEFRAMES[timeframe]
    for symbol, stamp, price, turnover, change, spread, oi, funding, bid, ask in rows:
        item = dict(symbol=symbol, timestamp=stamp, price=price, turnover=turnover, change_24h=change,
                    spread_bps=spread, open_interest=oi, funding_rate=funding, bid=bid, ask=ask,
                    direction="WAIT", strategy=strategy, p_up=None, p_down=None, expected_return=None,
                    rvol=None, rsi=None, zscore=None, cvd=None, oi_change=None, regime=None, roc12=None,
                    available_ms=None, reason="missing or stale ticker")
        result.append(item)
        if stamp is None or now - stamp > max_ticker_age or not price or price <= 0:
            continue
        if turnover is None or turnover < settings.minimum_turnover or spread is None or spread > settings.max_spread_bps:
            item["reason"] = "liquidity or spread filter"
            continue
        history = warmup(strategy)
        frame = research_frame(db, symbol, timeframe, now - step * history, now)
        if frame.empty or now - frame.iloc[-1].available_ms >= step * 2:
            item["reason"] = "missing or stale confirmed candle"
            continue
        row = frame.iloc[-1]
        item.update(available_ms=int(row.available_ms), rvol=numeric(row.rvol20), rsi=numeric(row.rsi14),
                    zscore=numeric(row.price_z20), cvd=numeric(row.cvd_observed_utc), oi_change=numeric(row.oi_change),
                    roc12=numeric(row.roc12), atr=numeric(row.atr14),
                    atr_pct=numeric(row.atr14 / row.close) if row.close > 0 else None,
                    vwap_gap=numeric(row.close / row.vwap_utc - 1) if row.vwap_utc > 0 else None,
                    imbalance=numeric(row.order_book_imbalance))
        volatility = frame.log_return.rolling(20).std()
        baseline = volatility.shift().rolling(40, min_periods=30).median().iloc[-1]
        if pd.notna(baseline) and pd.notna(volatility.iloc[-1]):
            item["regime"] = "high_volatility" if volatility.iloc[-1] > baseline else "low_volatility"
        if strategy == "probability":
            cost = 2 * (settings.taker_fee + settings.slippage) + spread / 10_000
            signals, estimates, _ = probability(frame, cost)
            estimate = estimates.iloc[-1]
            item.update(p_up=numeric(estimate.p_up), p_down=numeric(estimate.p_down))
            signal = signals.iloc[-1]
            if pd.notna(signal) and signal != 0:
                item["expected_return"] = numeric(estimate.expected_long if signal == 1 else estimate.expected_short)
        elif strategy == "regime_switch":
            signals, states = regime_switch(frame)
            signal = signals.iloc[-1]
            item["regime"] = states.iloc[-1] if pd.notna(states.iloc[-1]) else None
        else:
            signal = RULES[strategy](frame).iloc[-1]
        if pd.isna(signal):
            item["reason"] = "insufficient observations or out-of-sample validation"
        elif not signal:
            item["reason"] = "entry conditions unmet"
        else:
            item.update(direction="LONG" if signal == 1 else "SHORT", reason=f"{strategy} entry conditions met")
            if strategy == "momentum":
                boundary = "> +0.30%" if signal == 1 else "< −0.30%"
                item["decision_detail"] = f"ROC {row.roc12:+.2%} {boundary}"
    ranked = sorted(result, key=lambda r: (r["direction"] == "WAIT", -(r["expected_return"] or 0),
                                          -(r["turnover"] or 0), r["symbol"]))
    for index, item in enumerate(ranked, start=1):
        item["candidate_rank"] = index if item["direction"] != "WAIT" else None
    return ranked
