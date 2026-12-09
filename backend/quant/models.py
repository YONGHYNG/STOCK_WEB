"""Independent statistical models for quant research."""

import numpy as np
import pandas as pd
from sklearn.linear_model import LinearRegression, LogisticRegression
from sklearn.metrics import brier_score_loss
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler
from threadpoolctl import threadpool_limits


def linear_regression(features, target):
    return LinearRegression().fit(features, target)


def logistic_regression(features, target):
    with threadpool_limits(limits=1):
        return make_pipeline(StandardScaler(), LogisticRegression(max_iter=500)).fit(features, target)


def arima_forecast(values, steps=1, order=(1, 0, 1)):
    from statsmodels.tsa.arima.model import ARIMA

    return ARIMA(np.asarray(values), order=order).fit().forecast(steps)


def garch_volatility(returns, steps=1):
    from arch import arch_model

    result = arch_model(np.asarray(returns) * 100, mean="Zero", p=1, q=1).fit(disp="off")
    if result.convergence_flag:
        raise ValueError("GARCH optimization did not converge")
    return np.sqrt(result.forecast(horizon=steps).variance.iloc[-1].to_numpy()) / 100


def fit_ou(values, dt=1):
    sample = np.asarray(values, dtype=float)
    if dt <= 0 or len(sample) < 3 or np.std(sample[:-1]) == 0:
        raise ValueError("OU requires a positive time step and a varying sample")
    model = linear_regression(sample[:-1, None], sample[1:])
    phi = float(model.coef_[0])
    if not 0 < phi < 1:
        raise ValueError("The fitted series does not have a stationary OU discretization")
    speed = -np.log(phi) / dt
    error = sample[1:] - model.predict(sample[:-1, None])
    return {"speed": speed, "mean": model.intercept_ / (1 - phi),
            "volatility": np.std(error) * np.sqrt(2 * speed / (1 - phi ** 2)),
            "half_life": np.log(2) / speed}


def fit_hmm(returns, states=2):
    from hmmlearn.hmm import GaussianHMM

    with threadpool_limits(limits=1):
        return GaussianHMM(n_components=states, n_iter=100, random_state=0).fit(
            np.asarray(returns, dtype=float).reshape(-1, 1) * 100
        )


def filtered_hmm_states(model, returns):
    from scipy.stats import norm

    weights = model.startprob_.copy()
    variances = model.covars_.reshape(-1)
    means = model.means_.ravel()
    output = []
    for value in np.asarray(returns) * 100:
        likelihood = norm.logpdf(value, means, np.sqrt(variances))
        weights *= np.exp(likelihood - likelihood.max())
        weights /= weights.sum()
        output.append(weights.copy())
        weights = weights @ model.transmat_
    return np.asarray(output)


def kalman_trend(values, process_variance=1e-5, observation_variance=1e-3):
    if process_variance <= 0 or observation_variance <= 0:
        raise ValueError("Kalman variances must be positive")
    estimate, variance = None, observation_variance
    result = []
    for value in values:
        variance += process_variance
        if np.isfinite(value):
            if estimate is None:
                estimate = value
            gain = variance / (variance + observation_variance)
            estimate += gain * (value - estimate)
            variance *= 1 - gain
        result.append(estimate)
    return np.asarray(result, dtype=float)


def monte_carlo(returns, steps=30, paths=1000, seed=0):
    sample = np.asarray(returns, dtype=float)
    sample = sample[np.isfinite(sample)]
    if not len(sample) or steps < 1 or paths < 1:
        raise ValueError("Monte Carlo requires data and positive simulation dimensions")
    draws = np.random.default_rng(seed).choice(sample, (paths, steps), replace=True)
    return np.expm1(np.cumsum(draws, axis=1))


MODEL_FEATURES = ["log_return", "roc12", "rsi14", "rvol20", "price_z20", "volume_z20"]


def direction_study(frame, *, train_size=300, test_size=60, cost=0.0022):
    """Expanding history. Signal at bar close targets the next bar's open-to-close return."""
    if train_size < 60 or test_size < 20 or cost < 0:
        raise ValueError("Require at least 60 training rows, 20 test rows and nonnegative cost")
    frame = frame.reset_index(drop=True)
    x = frame[MODEL_FEATURES].replace([np.inf, -np.inf], np.nan)
    adjacent = frame["timestamp"].shift(-1) == frame["available_ms"]
    outcome = (frame["close"].shift(-1) / frame["open"].shift(-1) - 1).where(adjacent)
    direction = np.sign(outcome)
    output = pd.DataFrame(np.nan, index=frame.index,
                          columns=["p_up", "p_down", "p_flat", "expected_long", "expected_short"])
    diagnostics = []
    for start in range(train_size + 1, len(frame), test_size):
        train = x.iloc[:start - 1].dropna().index.intersection(outcome.dropna().index)
        test = x.iloc[start:start + test_size].dropna().index
        labels = direction.loc[train]
        if len(train) < 60 or not {-1, 1}.issubset(set(labels)) or test.empty:
            continue
        model = logistic_regression(x.loc[train], labels)
        probabilities = pd.DataFrame(model.predict_proba(x.loc[test]), index=test, columns=model.classes_)
        p_up, p_down = probabilities[1], probabilities[-1]
        realized = test.intersection(outcome.dropna().index)
        if len(realized):
            up, down = direction.loc[realized].eq(1), direction.loc[realized].eq(-1)
            brier = (brier_score_loss(up, p_up.loc[realized]) + brier_score_loss(down, p_down.loc[realized])) / 2
            baseline = (((up - labels.eq(1).mean()) ** 2).mean() + ((down - labels.eq(-1).mean()) ** 2).mean()) / 2
            diagnostics.append({"n": len(realized), "brier": float(brier), "baseline": float(baseline)})
        prior = diagnostics[:-1] if len(realized) else diagnostics
        n = sum(fold["n"] for fold in prior)
        if n < 60 or sum(fold["n"] * (fold["baseline"] - fold["brier"]) for fold in prior) <= 0:
            continue
        conditional_up = outcome.loc[train][labels.eq(1)].mean()
        conditional_down = outcome.loc[train][labels.eq(-1)].mean()
        expected = p_up * conditional_up + p_down * conditional_down
        output.loc[test] = np.column_stack([p_up, p_down, 1 - p_up - p_down, expected - cost, -expected - cost])
    return output, diagnostics
