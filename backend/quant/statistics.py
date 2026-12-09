"""Descriptive statistics for research observations."""

import numpy as np
import pandas as pd


def log_returns(prices: pd.Series) -> pd.Series:
    return np.log(prices.where(prices > 0)).diff()


def rolling_zscore(values: pd.Series, window: int) -> pd.Series:
    rolling = values.rolling(window)
    spread = rolling.std(ddof=0)
    return (values - rolling.mean()) / spread.where(spread > 0)


def describe(values: pd.Series) -> pd.Series:
    sample = values.replace([np.inf, -np.inf], np.nan).dropna()
    return sample.describe(percentiles=[0.05, 0.25, 0.5, 0.75, 0.95])


def conditional_probability(event: pd.Series, condition: pd.Series) -> tuple[float, int]:
    """Return an empirical frequency and its denominator on aligned observations."""
    sample = pd.concat([event.rename("event"), condition.rename("condition")], axis=1).dropna()
    selected = sample.loc[sample["condition"].astype(bool), "event"]
    return float(selected.astype(bool).mean()), len(selected)


def correlations(returns: pd.DataFrame, min_observations: int = 2) -> pd.DataFrame:
    return returns.replace([np.inf, -np.inf], np.nan).corr(min_periods=min_observations)


def autocorrelations(values: pd.Series, max_lag: int) -> pd.Series:
    if max_lag < 1:
        raise ValueError("max_lag must be positive")
    return pd.Series({lag: values.autocorr(lag=lag) for lag in range(1, max_lag + 1)}, name="autocorrelation")
