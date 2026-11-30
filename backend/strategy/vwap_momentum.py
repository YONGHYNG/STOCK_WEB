"""AURA-4B 논문 부록 C의 모멘텀 외삽을 BTCUSDT 5분봉에 적용합니다."""
import math

import pandas as pd


HORIZON_BARS = 6
LOOKBACK_BARS = 12
SIGNAL_SUFFIX = "_VWAP_MOMENTUM"


def forecast_log_return(frame: pd.DataFrame) -> float | None:
    bars = frame.tail(HORIZON_BARS + LOOKBACK_BARS)
    if len(bars) != HORIZON_BARS + LOOKBACK_BARS:
        return None
    if not bars["timestamp"].diff().iloc[1:].eq(300_000).all():
        return None

    vwaps = []
    for window in (bars.head(HORIZON_BARS), bars.tail(HORIZON_BARS)):
        volume = window["volume"]
        typical_price = (window["high"] + window["low"] + window["close"]) / 3
        if not all(math.isfinite(v) and v >= 0 for v in volume):
            return None
        if not all(math.isfinite(p) and p > 0 for p in typical_price):
            return None
        total_volume = float(volume.sum())
        if not math.isfinite(total_volume) or total_volume <= 0:
            return None
        vwap = float((typical_price * volume).sum() / total_volume)
        if not math.isfinite(vwap) or vwap <= 0:
            return None
        vwaps.append(vwap)

    earlier, current = vwaps
    return (math.log(current) - math.log(earlier)) * HORIZON_BARS / LOOKBACK_BARS
