"""Shared portfolio simulation for historical bars and paper market snapshots."""

from dataclasses import asdict, dataclass, field
from math import isfinite, sqrt

import numpy as np
import pandas as pd

from backend.quant.public_api import DAY_MS


@dataclass(frozen=True)
class Settings:
    capital: float = 10_000
    leverage: float = 2
    allocation: float = 0.10
    max_exposure: float = 0.80
    max_positions: int = 5
    max_daily_loss: float = 0  # 0 disables the UTC daily loss lock
    stop: float = 0.02
    take: float = 0.04
    hold_minutes: int = 240
    maker_fee: float = 0.0004
    taker_fee: float = 0.0006
    slippage: float = 0.0005
    maintenance_margin: float = 0.005
    participation: float = 0.01
    order_type: str = "market"
    limit_offset: float = 0.001
    max_correlation: float = 0.80
    minimum_turnover: float = 1_000_000
    max_spread_bps: float = 20
    # A neutral rule value keeps the position; only the opposite signal, risk limits or time close it.
    exit_on_neutral: bool = False
    cooldown_minutes: int = 0

    def __post_init__(self):
        if any(not isfinite(value) for value in asdict(self).values() if isinstance(value, (int, float))):
            raise ValueError("Settings must be finite")
        if self.capital <= 0 or not 1 <= self.leverage <= 100 or self.max_positions < 1 or self.hold_minutes < 1:
            raise ValueError("Invalid capital, leverage, position limit or holding time")
        positive = (self.allocation, self.max_exposure, self.stop, self.take, self.participation,
                    self.max_correlation)
        if any(not 0 < value <= 1 for value in positive):
            raise ValueError("Allocation, exposure, stops and limits must be in (0, 1]")
        if not 0 <= self.max_daily_loss <= 1:
            raise ValueError("Daily loss limit must be in [0, 1]; 0 disables it")
        if self.order_type not in {"market", "limit"} or not 0 <= self.limit_offset < 1:
            raise ValueError("Invalid order type or limit offset")
        if not 0 <= self.maintenance_margin < 1 / self.leverage:
            raise ValueError("Maintenance margin must be below initial margin")
        if any(not 0 <= value < 1 for value in (self.maker_fee, self.taker_fee, self.slippage)):
            raise ValueError("Fees and slippage must be in [0, 1)")
        if self.minimum_turnover < 0 or self.max_spread_bps <= 0:
            raise ValueError("Invalid liquidity filters")
        if not isinstance(self.exit_on_neutral, bool) or not 0 <= self.cooldown_minutes <= 1440:
            raise ValueError("Invalid exit rule or cooldown (0–1440 minutes)")


@dataclass
class Position:
    side: int
    qty: float
    price: float
    fee: float
    opened: int
    strategy: str
    funding: float = 0
    hold_minutes: int = 0  # 0 uses Settings.hold_minutes


@dataclass
class Portfolio:
    cash: float
    positions: dict[str, Position] = field(default_factory=dict)
    marks: dict[str, float] = field(default_factory=dict)
    trades: list[dict] = field(default_factory=list)
    day: int = -1
    day_equity: float = 0
    halted: bool = False
    daily_locked: bool = False
    closed_at: dict[str, int] = field(default_factory=dict)

    def equity(self):
        return self.cash + sum(
            p.side * p.qty * (self.marks.get(symbol, p.price) - p.price)
            for symbol, p in self.positions.items()
        )

    def settle(self, symbol, rate, mark=None):
        if symbol in self.positions:
            p = self.positions[symbol]
            payment = -p.side * p.qty * (mark or self.marks.get(symbol, p.price)) * rate
            self.cash += payment
            p.funding += payment

    def begin(self, stamp):
        if stamp // DAY_MS != self.day:
            self.day = stamp // DAY_MS
            self.day_equity = self.equity()
            self.daily_locked = False
            self.closed_at = {s: t for s, t in self.closed_at.items() if stamp - t < DAY_MS}

    def check_daily_limit(self, cfg):
        if not cfg.max_daily_loss:
            self.daily_locked = False
            return False
        if self.equity() <= self.day_equity * (1 - cfg.max_daily_loss):
            self.daily_locked = True
        return self.daily_locked

    def close(self, symbol, price, stamp, reason, cfg, spread_bps=0):
        p = self.positions.pop(symbol)
        self.closed_at[symbol] = stamp
        raw = price
        price = max(raw * 1e-9, raw * (1 - p.side * (cfg.slippage + spread_bps / 20_000)))
        fee = p.qty * price * cfg.taker_fee
        pnl = p.side * p.qty * (price - p.price)
        self.cash += pnl - fee
        self.trades.append({
            "symbol": symbol, "strategy": p.strategy, "side": p.side, "opened": p.opened,
            "closed": stamp, "entry": p.price, "exit": price, "qty": p.qty, "fees": p.fee + fee,
            "funding": p.funding, "pnl": pnl - p.fee - fee + p.funding, "reason": reason,
        })

    def enter(self, symbol, side, price, liquidity, stamp, cfg, strategy, *, maker=False, spread_bps=0,
              correlation=None, hold_minutes=0, size_scale=1.0):
        equity = self.equity()
        if self.halted:
            return "halted"
        if symbol in self.positions:
            return "held"
        if stamp - self.closed_at.get(symbol, stamp - 10**15) < cfg.cooldown_minutes * 60_000:
            return "cooldown"
        if len(self.positions) >= cfg.max_positions:
            return "position_limit"
        if equity <= 0 or self.check_daily_limit(cfg):
            return "daily_loss"
        if correlation and any(
            correlation(symbol, other) * side * position.side >= cfg.max_correlation
            for other, position in self.positions.items()
        ):
            return "correlation_limit"
        gross = sum(p.qty * self.marks.get(s, p.price) for s, p in self.positions.items())
        scale = min(2.0, max(0.25, float(size_scale or 1.0)))
        notional = min(equity * cfg.allocation * cfg.leverage * scale,
                       equity * min(cfg.leverage, cfg.max_exposure) - gross, liquidity * cfg.participation)
        if notional <= 0 or not isfinite(notional):
            return "exposure_or_liquidity"
        fill = price if maker else price * (1 + side * (cfg.slippage + spread_bps / 20_000))
        if fill <= 0:
            return "invalid_quote"
        fee = notional * (cfg.maker_fee if maker else cfg.taker_fee)
        self.cash -= fee
        self.positions[symbol] = Position(side, notional / fill, fill, fee, stamp, strategy, hold_minutes=int(hold_minutes or 0))
        return "opened"


def risk_exit(position, opening, low, high, cfg):
    side, entry = position.side, position.price
    liquidation_move = (1 / cfg.leverage - cfg.maintenance_margin) / (1 - side * cfg.maintenance_margin)
    adverse = low if side == 1 else high
    favorable = high if side == 1 else low
    liquidation = entry * (1 - side * liquidation_move)
    stop = entry * (1 - side * cfg.stop)
    take = entry * (1 + side * cfg.take)
    if side * (opening - liquidation) <= 0:
        return opening, "liquidation"
    if side * (opening - stop) <= 0:
        return opening, "stop"
    if side * (stop - liquidation) <= 0 and side * (adverse - liquidation) <= 0:
        return liquidation, "liquidation"
    if side * (adverse - stop) <= 0:
        return stop, "stop"
    if side * (favorable - take) >= 0:
        return take, "take"
    return None


def exit_signal(action, position, cfg):
    if position.hold_minutes:
        return False  # horizon-planned position: only risk limits and the horizon close it
    return action == -position.side or (cfg.exit_on_neutral and action == 0)


def run(frames, signals, cfg=Settings(), *, funding=(), eligible=None, strategy="research"):
    """Simulate one shared portfolio. Signals are indexed like their source frames."""
    account = Portfolio(cfg.capital)
    equity = []
    orders = {}
    spreads = {}
    indexed = {}
    for symbol, frame in frames.items():
        frame = frame.copy().reset_index(drop=True)
        frame["signal"] = signals[symbol].to_numpy()
        indexed[symbol] = frame.set_index("timestamp").sort_index()
    if not indexed or all(frame.empty for frame in indexed.values()):
        return metrics([], [], cfg.capital), []
    timestamps = sorted({int(stamp) for frame in indexed.values() for stamp in frame.index})
    events = iter(sorted(funding))
    settlement = next(events, None)
    returns = pd.concat({s: frame["log_return"] for s, frame in indexed.items()}, axis=1).sort_index()
    for stamp in timestamps:
        account.begin(stamp)
        while settlement is not None and settlement[0] <= stamp:
            ts, symbol, rate = settlement
            if ts >= timestamps[0]:
                account.settle(symbol, rate)
            settlement = next(events, None)
        bars = {symbol: frame.loc[stamp] for symbol, frame in indexed.items() if stamp in frame.index}
        account.marks.update({symbol: bar.open for symbol, bar in bars.items()})
        daily_locked = account.check_daily_limit(cfg)
        entry_prices = {}
        entries = []
        for symbol, bar in bars.items():
            order = orders.pop(symbol, None)
            action = order[0] if order and order[1] == stamp else None
            spread = spreads.get(symbol, 0)
            listed = eligible is None or eligible(symbol, stamp)
            if symbol in account.positions:
                p = account.positions[symbol]
                gap = risk_exit(p, bar.open, bar.open, bar.open, cfg)
                if gap:
                    account.close(symbol, gap[0], stamp, gap[1], cfg, spread)
                elif daily_locked or not listed or stamp - p.opened >= (p.hold_minutes or cfg.hold_minutes) * 60_000 or exit_signal(action, p, cfg):
                    reason = ("daily_loss" if daily_locked else "unlisted" if not listed else
                              "signal" if exit_signal(action, p, cfg) else "timeout")
                    account.close(symbol, bar.open, stamp, reason, cfg, spread)
            if action in (-1, 1) and listed and spread <= cfg.max_spread_bps and (
                order[4] is None or order[4] >= cfg.minimum_turnover
            ):
                maker = cfg.order_type == "limit"
                price = order[2] * (1 - action * cfg.limit_offset) if maker else bar.open
                touched = bar.low <= price if action == 1 else bar.high >= price
                if not maker or touched:
                    entries.append((symbol, action, price, order[3], maker))
            if pd.notna(bar.signal):
                turnover = bar.get("turnover_usdt")
                orders[symbol] = (int(bar.signal), bar.available_ms, bar.close, bar.quote_volume,
                                  float(turnover) if pd.notna(turnover) else None)

        def corr(a, b):
            pair = returns.loc[returns.index < stamp, [a, b]].tail(60).dropna()
            return pair[a].corr(pair[b]) if len(pair) >= 20 and (pair.std() > 0).all() else 0

        paired = strategy == "pair"
        if paired and len(account.positions) == 1:
            symbol = next(iter(account.positions))
            if symbol in bars:
                account.close(symbol, bars[symbol].open, stamp, "pair_exit", cfg, spreads.get(symbol, 0))
            entries.clear()
        if paired and (account.positions or len(entries) != 2 or sum(entry[1] for entry in entries) != 0):
            entries.clear()
        cash_before = account.cash
        for symbol, action, price, volume, maker in entries:
            account.enter(symbol, action, price, volume, stamp, cfg, strategy, maker=maker, correlation=corr,
                          spread_bps=spreads.get(symbol, 0))
            if maker and symbol in account.positions and account.positions[symbol].opened == stamp:
                entry_prices[symbol] = price
        if paired and entries and len(account.positions) != 2:
            account.positions.clear()
            account.cash = cash_before
            entry_prices.clear()
        for symbol, bar in bars.items():
            if symbol in account.positions:
                opening = entry_prices.get(symbol, bar.open)
                exit_at = risk_exit(account.positions[symbol], opening, bar.low, bar.high, cfg)
                # A limit touch does not establish whether a favorable extreme followed the fill.
                if exit_at and (symbol not in entry_prices or exit_at[1] != "take"):
                    account.close(symbol, exit_at[0], stamp, exit_at[1], cfg, spreads.get(symbol, 0))
        if paired and len(account.positions) == 1:
            symbol = next(iter(account.positions))
            if symbol in bars:
                account.close(symbol, bars[symbol].close, stamp, "pair_exit", cfg, spreads.get(symbol, 0))
        for symbol, bar in bars.items():
            spread = bar.get("spread_bps")
            if pd.notna(spread) and spread >= 0:
                spreads[symbol] = spread
            else:
                spreads.pop(symbol, None)
        account.marks.update({symbol: bar.close for symbol, bar in bars.items()})
        account.check_daily_limit(cfg)
        equity.append((stamp, account.equity()))
    finish = max(int(frame["available_ms"].iloc[-1]) for frame in indexed.values() if not frame.empty)
    while settlement is not None and settlement[0] < finish:
        _, symbol, rate = settlement
        account.settle(symbol, rate)
        settlement = next(events, None)
    for symbol in list(account.positions):
        account.close(symbol, account.marks[symbol], finish, "end", cfg, spreads.get(symbol, 0))
    equity[-1] = (timestamps[-1], account.equity())
    return metrics(equity, account.trades, cfg.capital), account.trades


def metrics(equity, trades, capital):
    pnl = np.array([t["pnl"] for t in trades], dtype=float)
    upside, downside = pnl[pnl > 0], pnl[pnl < 0]
    avg_win = float(upside.mean()) if len(upside) else None
    avg_loss = float(downside.mean()) if len(downside) else None
    streak = max_streak = 0
    for value in pnl:
        streak = streak + 1 if value < 0 else 0
        max_streak = max(streak, max_streak)
    values = np.array([capital] + [v for _, v in equity], dtype=float)
    days = max(1, (equity[-1][0] - equity[0][0]) / DAY_MS) if equity else 1
    drawdown = float(np.max(1 - values / np.maximum.accumulate(values)))
    cumulative = float(values[-1] / capital - 1)
    with np.errstate(over="ignore"):
        cagr = float(np.power(1 + cumulative, 365 / days) - 1) if cumulative >= -1 and equity else None
    if cagr is not None and not isfinite(cagr):
        cagr = None
    days_equity = pd.Series(dict((stamp // DAY_MS, value) for stamp, value in equity), dtype=float)
    daily = days_equity.reindex(range(int(days_equity.index.min()), int(days_equity.index.max()) + 1)).ffill() if len(days_equity) else days_equity
    changes = daily / daily.shift(fill_value=capital).where(lambda x: x > 0) - 1
    sharpe = changes.mean() / changes.std(ddof=1) * sqrt(365) if len(changes) > 1 and changes.std(ddof=1) > 0 else None
    downside_risk = float(np.sqrt((changes.clip(upper=0) ** 2).mean())) if len(changes) else 0
    trade_returns = [t["pnl"] / (t["entry"] * t["qty"]) for t in trades]
    return {
        "trades": len(trades), "trades_per_day": len(trades) / days, "return": cumulative, "cagr": cagr,
        "win_rate": len(upside) / len(trades) if trades else None, "average_win": avg_win,
        "average_loss": avg_loss, "payoff_ratio": avg_win / -avg_loss if avg_win and avg_loss else None,
        "profit_factor": float(upside.sum() / -downside.sum()) if len(downside) else None,
        "expectancy": float(np.mean(trade_returns)) if trades else None, "max_drawdown": drawdown,
        "sharpe": sharpe, "sortino": changes.mean() / downside_risk * sqrt(365) if downside_risk > 0 else None,
        "calmar": cagr / drawdown if drawdown and cagr is not None else None, "max_loss_streak": max_streak,
        "fees": sum(t["fees"] for t in trades), "funding": sum(t["funding"] for t in trades),
        "average_hold_minutes": sum(t["closed"] - t["opened"] for t in trades) / len(trades) / 60_000 if trades else None,
        "ending_equity": float(values[-1]),
    }
