"""Bounded screening tiers that share existing strategy and feature functions."""

from dataclasses import dataclass
from time import perf_counter

import numpy as np
import pandas as pd

from backend.quant.features import append_confirmed, calculate_candle_window, incremental_state, market_observations, raw_candles
from backend.quant.models import direction_study
from backend.quant.public_api import DAY_MS, TIMEFRAMES
from backend.quant.scanner import numeric
from backend.quant import aura
from backend.quant.strategies import RULES, regime_switch, warmup


@dataclass(frozen=True)
class PipelineSettings:
    market_seconds: int = 5
    analysis_seconds: int = 10
    precision_seconds: int = 15
    first_limit: int = 100
    second_limit: int = 30
    precision_limit: int = 10
    dwell_seconds: int = 120

    def __post_init__(self):
        if any(type(value) is not int for value in vars(self).values()):
            raise ValueError("Pipeline settings require integers")
        if (not 1 <= self.precision_limit <= self.second_limit <= self.first_limit <= 100
                or self.precision_limit > 10 or self.second_limit > 30):
            raise ValueError("Require precision ≤ strategy shortlist ≤ liquidity shortlist with caps 10/30/100")
        if not all(5 <= value <= 300 for value in (self.market_seconds,self.analysis_seconds,self.precision_seconds)):
            raise ValueError("Refresh intervals must be 5–300 seconds")
        if not 30 <= self.dwell_seconds <= 3600:
            raise ValueError("Candidate dwell must be 30–3600 seconds")


PRECISE_RULES = {"orderflow", "open_interest", "liquidations", "probability", "regime_switch"}


def ticker_row(values, strategy):
    symbol, ts, price, turnover, change, bid, ask, spread, bid_size, ask_size, oi, funding = values
    return dict(symbol=symbol, timestamp=ts, price=price, turnover=turnover, change_24h=change, bid=bid, ask=ask,
                spread_bps=spread, bid_size=bid_size, ask_size=ask_size, open_interest=oi, funding_rate=funding,
                strategy=strategy, direction="WAIT", available_ms=None, reason="missing or stale ticker",
                p_up=None, p_down=None, expected_return=None, candidate_rank=None, stage=0)


def liquid(row, now, cfg, max_age):
    return (row["timestamp"] is not None and 0 <= now - row["timestamp"] <= max_age
            and row["price"] is not None and row["price"] > 0
            and row["turnover"] is not None and row["turnover"] >= cfg.minimum_turnover
            and row["spread_bps"] is not None and row["spread_bps"] <= cfg.max_spread_bps
            and row["bid_size"] is not None and row["bid_size"] > 0
            and row["ask_size"] is not None and row["ask_size"] > 0)


def held_ranking(eligible, previous, limit, now, dwell_ms, retain_if=None):
    allowed = set(eligible) if retain_if is None else retain_if
    retained = [s for s, stamp in previous.items() if s in allowed and now-stamp < dwell_ms][:limit]
    selected = list(dict.fromkeys([*retained,*eligible]))[:limit]
    return {s: previous.get(s, now) for s in selected}


class Funnel:
    """Used by one synchronous worker at a time. Observed candle data stays read-only."""

    def __init__(self):
        self.tech = {}
        self.deep = {}
        self.evaluated = {}
        self.models = {}
        self.first = {}
        self.precise = {}
        self.stats = {}
        self.analysis_key = None
        self.current = []
        self.candidate_details = {}
        self.strategy_matches = set()
        self.shortlist = []
        self.technical_ms = 0
        self.precision_ms = 0
        self.series_appends = 0
        self.series_rebuilds = 0
        self.position_decisions = {}
        self.aura = None            # aura.ModelRun used by the aura_ml strategy
        self.aura_forecasts = {}    # symbol -> (prediction, decision_ms, base_vwap) for the newest confirmed bar
        self.aura_key = None
        self.aura_tried = set()

    def refresh_aura(self, db, symbols, now, timeframe):
        run = self.aura
        if run is None or run.timeframe != timeframe:
            self.aura_forecasts, self.aura_key = {}, None
            return
        key = (run.model_id, now // TIMEFRAMES[timeframe] * TIMEFRAMES[timeframe])
        if key != self.aura_key:
            self.aura_forecasts, self.aura_tried, self.aura_key = {}, set(), key
        missing = sorted(set(symbols) - self.aura_tried)
        if missing:
            self.aura_tried.update(missing)
            self.aura_forecasts.update(aura.forecast(db, run, missing, now))

    def aura_signal(self, symbol):
        run, item = self.aura, self.aura_forecasts.get(symbol)
        if run is None or item is None:
            return None
        if aura.REQUIRE_EDGE and not run.tradable:
            return 0.0
        if not self.aura_in_band(run, item):
            return 0.0
        return float(np.sign(item[0])) if abs(item[0]) >= run.threshold else 0.0

    @staticmethod
    def aura_in_band(run, item):
        policy = run.policy or {}
        vol = item[3]
        if policy.get("vol_limit") is not None and (vol is None or vol > policy["vol_limit"]):
            return False
        return policy.get("vol_floor") is None or (vol is not None and vol >= policy["vol_floor"])

    def aura_size(self, symbol):
        run, item = self.aura, self.aura_forecasts.get(symbol)
        policy = (run.policy or {}) if run else {}
        if item is None or policy.get("sizing") != "inverse_vol" or not item[3] or not policy.get("vol_median"):
            return 1.0
        return float(aura.size_scale([item[3]], policy["vol_median"], "inverse_vol")[0])

    def aura_detail(self, symbol):
        run, item = self.aura, self.aura_forecasts.get(symbol)
        if run is None or item is None:
            return None
        minutes = run.horizon * TIMEFRAMES[run.timeframe] // 60_000
        text = f"AURA 예측 {item[0]:+.2%} / {minutes}분 · 기준 ±{run.threshold:.2%}"
        if not self.aura_in_band(run, item):
            text += " · 변동성 조건 밖이라 제외"
        if run.tradable:
            return text
        return text + (" · 검증 미통과로 진입 보류" if aura.REQUIRE_EDGE else " · 검증 순수익 음수(모의 진입 허용)")

    def technical(self, db, symbol, frame, now, bars):
        """Cached confirmed-candle window with at least `bars` candles after the indicator warm-up."""
        step = TIMEFRAMES[frame]
        end = now // step * step
        start = ((end - bars*step - 34*step)//DAY_MS)*DAY_MS
        first, latest, count = db.execute(
            "SELECT MIN(timestamp),MAX(timestamp),COUNT(*) FROM candles "
            "WHERE symbol=? AND timeframe=? AND timestamp>=? AND timestamp<?", (symbol,frame,start,end)
        ).fetchone()
        if latest is None:
            return None
        key = (symbol,frame,bars)
        entry = self.tech.get(key)
        if entry and entry[:4] == (start,first,latest,count):
            return entry[4]
        if entry and first == entry[1] and latest > entry[2]:
            increment = raw_candles(db,symbol,frame,entry[2]+step,end)
            if (start == entry[0] and latest == entry[2]+step and len(increment)==1
                    and count==entry[3]+1):
                data,state = append_confirmed(entry[4],increment,step,entry[5])
                self.tech[key] = (start,first,latest,count,data,state)
                self.series_appends += 1
                return data
            existing = entry[4].loc[entry[4].timestamp>=start,increment.columns]
            raw = (pd.concat([existing,increment],ignore_index=True) if len(existing)+len(increment)==count
                   else raw_candles(db,symbol,frame,start,end))
        else:
            raw = raw_candles(db,symbol,frame,start,end)
        data = calculate_candle_window(raw,step)
        self.tech[key] = (start,first,latest,count,data,incremental_state(data,step))
        self.series_rebuilds += 1
        return data

    def precision(self, db, row, data, now, frame, strategy, eligible):
        symbol = row["symbol"]
        step = TIMEFRAMES[frame]
        if data is None or len(data) < 34 or not data.timestamp.diff().tail(33).eq(step).all():
            row["reason"] = "insufficient observations or out-of-sample validation"
            return
        latest = int(data.available_ms.iloc[-1])
        if now - latest >= step*2:
            row["reason"] = "missing or stale confirmed candle"
            return
        start = int(data.timestamp.iloc[0])//DAY_MS*DAY_MS
        key = (symbol,frame,strategy)
        start_ms = latest - warmup(strategy)*step
        # The auxiliary model can use a larger candle window without changing the selected rule's input.
        inspection = (latest,len(data),start)
        observed = tuple(db.execute(
            f"SELECT MAX(timestamp) FROM {table} WHERE symbol=? AND timestamp>=? AND timestamp<?",
            (symbol,latest-step,latest),
        ).fetchone()[0] for table in ("tickers","fills","books","liquidations"))
        stamp = (*inspection,*observed)
        entry = self.deep.get(key)
        if entry is None or entry[0] != stamp:
            detail = market_observations(db,data,symbol,frame,start,latest,compact=True)
            if strategy == "liquidations":
                events = pd.read_sql_query(
                    "SELECT timestamp / ? * ? AS timestamp, "
                    "SUM(CASE WHEN side='buy' THEN amount ELSE 0 END) AS liquidation_long, "
                    "SUM(CASE WHEN side='sell' THEN amount ELSE 0 END) AS liquidation_short FROM liquidations "
                    "WHERE symbol=? AND source='ws_quote' AND timestamp>=? AND timestamp<? GROUP BY 1",
                    db,params=(step,step,symbol,start,latest),
                ).astype({"timestamp":"int64"})
                detail = detail.merge(events,on="timestamp",how="left")
            model = self.models.get((symbol,frame))
            if model is None or model[0] != inspection:
                predictions = direction_study(detail.tail(900),cost=0)[0].iloc[-1] if len(detail)>=360 else None
                self.models[symbol,frame] = (inspection,predictions)
            else:
                predictions = model[1]
            rule_frame = detail.loc[detail.timestamp>=start_ms]
            regime = None
            if strategy == "probability":
                signal = None
            elif strategy == "regime_switch":
                signals, states = regime_switch(rule_frame)
                signal, regime = numeric(signals.iloc[-1]), states.iloc[-1]
            elif strategy == "aura_ml":
                signal = None
            else:
                signal = numeric(RULES[strategy](rule_frame).iloc[-1])
            entry = (stamp,detail.iloc[-1],predictions,signal,regime)
            self.deep[key] = entry
        _, last, predictions, signal, regime = entry
        if strategy == "aura_ml":
            signal = self.aura_signal(symbol)
        row.update(cvd=numeric(last.cvd_observed_utc),oi_change=numeric(last.oi_change),
                   imbalance=numeric(last.order_book_imbalance))
        if pd.notna(regime):
            row["regime"] = regime
        if predictions is not None:
            row.update(p_up=numeric(predictions.p_up),p_down=numeric(predictions.p_down))
            cost = 2*(eligible.taker_fee+eligible.slippage) + (row["spread_bps"] or 0)/10_000
            if strategy == "probability" and row["p_up"] is not None:
                signal = (1 if predictions.p_up>=.55 and predictions.expected_long>cost else
                          -1 if predictions.p_down>=.55 and predictions.expected_short>cost else 0)
            if signal:
                expected = predictions.expected_long if signal>0 else predictions.expected_short
                row["expected_return"] = numeric(expected-cost)
        if strategy == "aura_ml" and symbol in self.aura_forecasts:
            cost = self.aura.cost + (row["spread_bps"] or 0)/10_000
            row["expected_return"] = numeric(abs(self.aura_forecasts[symbol][0]) - cost) if signal else None
            row["decision_detail"] = self.aura_detail(symbol)
            row["hold_minutes"] = aura.hold_minutes(self.aura)
            row["size_scale"] = self.aura_size(symbol)
        if signal is None:
            row["reason"] = "insufficient observations or out-of-sample validation"
        elif signal:
            row.update(direction="LONG" if signal>0 else "SHORT",reason=f"{strategy} entry conditions met")
            if strategy == "momentum":
                row["decision_detail"] = f"ROC {row['roc12']:+.2%}"
            elif strategy == "trend_pullback" and row.get("zscore") is not None:
                trend = "상승추세 눌림" if signal > 0 else "하락추세 반등"
                row["decision_detail"] = f"{trend} · Z {row['zscore']:+.2f}"
        else:
            row["reason"] = "entry conditions unmet"

    def scan(self, db, market, held, now, config, *, timeframe, strategy, settings, stage2=True, stage3=True):
        started = perf_counter()
        rows = {values[0]: ticker_row(values,strategy) for values in market}
        eligible = []
        for row in rows.values():
            if liquid(row,now,settings,config.market_seconds*3000):
                eligible.append(row)
                row.update(stage=1,reason="liquidity shortlist limit")
            elif row["timestamp"] is not None and now-row["timestamp"]<=config.market_seconds*3000:
                row["reason"] = "liquidity or spread filter"
        eligible.sort(key=lambda r:(-r["turnover"],r["spread_bps"],r["symbol"]))
        if self.analysis_key != (timeframe,strategy):
            self.shortlist, self.precise, self.candidate_details = [], {}, {}
            self.analysis_key = (timeframe,strategy)
            stage2 = stage3 = True
        self.first = held_ranking([r["symbol"] for r in eligible],self.first,config.first_limit,now,config.dwell_seconds*1000)
        first_ms = (perf_counter()-started)*1000
        if strategy == "aura_ml" and (stage2 or stage3):
            self.refresh_aura(db, [*self.first, *held], now, timeframe)
        if stage2:
            started = perf_counter()
            shortlist = []
            self.candidate_details = {}
            self.strategy_matches = set()
            for symbol in set(self.first)|set(held):
                data = self.technical(db,symbol,timeframe,now,96 if strategy in PRECISE_RULES else warmup(strategy))
                if data is None or now-data.available_ms.iloc[-1]>=TIMEFRAMES[timeframe]*2:
                    continue
                cache = self.evaluated.get((symbol,timeframe,strategy))
                if cache is None or cache[0] is not data or (strategy == "aura_ml" and cache[1] != self.aura_signal(symbol)):
                    last = data.iloc[-1]
                    rule_frame = data.loc[data.timestamp>=last.available_ms-warmup(strategy)*TIMEFRAMES[timeframe]]
                    signal = (None if strategy in PRECISE_RULES else self.aura_signal(symbol) if strategy == "aura_ml"
                              else numeric(RULES[strategy](rule_frame).iloc[-1]))
                    volatility = rule_frame.log_return.rolling(20).std()
                    median = volatility.shift().rolling(40,min_periods=30).median().iloc[-1]
                    regime = None if not pd.notna(median) or not pd.notna(volatility.iloc[-1]) else (
                        "high_volatility" if volatility.iloc[-1]>median else "low_volatility")
                    metrics = dict(available_ms=int(last.available_ms),rvol=numeric(last.rvol20),
                        rsi=numeric(last.rsi14),zscore=numeric(last.price_z20),roc12=numeric(last.roc12),atr=numeric(last.atr14),
                        atr_pct=numeric(last.atr14/last.close) if last.close>0 else None,
                        vwap_gap=numeric(last.close/last.vwap_utc-1) if last.vwap_utc>0 else None,regime=regime)
                    if strategy == "aura_ml":
                        metrics["decision_detail"] = self.aura_detail(symbol)
                    cache = (data,signal,metrics)
                    self.evaluated[symbol,timeframe,strategy] = cache
                _,signal,self.candidate_details[symbol] = cache
                if symbol in self.first and (signal or strategy in PRECISE_RULES):
                    shortlist.append((symbol, rows[symbol]["turnover"]))
                    self.strategy_matches.add(symbol)
            self.shortlist = [s for s,_ in sorted(shortlist,key=lambda item:(-item[1],item[0]))[:config.second_limit]]
            self.technical_ms = (perf_counter()-started)*1000
        for symbol in self.first:
            rows[symbol].update(stage=2,reason="missing or stale confirmed candle")
        for symbol, fields in self.candidate_details.items():
            if symbol in rows and (symbol in self.first or symbol in held):
                reason = ("precision shortlist limit" if symbol in self.shortlist else
                          "strategy shortlist limit" if symbol in self.strategy_matches else "entry conditions unmet")
                rows[symbol].update(fields,reason=reason)
        self.precise = held_ranking([s for s in self.shortlist if s in self.first],self.precise,
                                    config.precision_limit,now,config.dwell_seconds*1000,
                                    retain_if=self.first.keys() & self.candidate_details.keys())
        started = perf_counter()
        if stage3:
            self.position_decisions = {}
            for symbol in set(self.precise)|set(held):
                if symbol not in rows:
                    continue
                row = rows[symbol].copy()
                row["stage"] = 3 if symbol in self.precise else row["stage"]
                model = symbol in self.precise or strategy in PRECISE_RULES
                data = self.technical(db,symbol,timeframe,now,max(900 if model else 96,warmup(strategy)))
                self.precision(db,row,data,now,timeframe,strategy,settings)
                self.position_decisions[symbol] = {key: row[key] for key in (
                    "direction","reason","p_up","p_down","expected_return","cvd","oi_change","imbalance","regime","stage")}
                self.position_decisions[symbol]["decision_detail"] = row.get("decision_detail")
                self.position_decisions[symbol]["hold_minutes"] = row.get("hold_minutes")
                self.position_decisions[symbol]["size_scale"] = row.get("size_scale")
                if row["direction"] != "WAIT":
                    self.position_decisions[symbol]["available_ms"] = int(data.available_ms.iloc[-1])
            self.precision_ms = (perf_counter()-started)*1000
        for symbol,fields in self.position_decisions.items():
            if symbol in rows and (symbol in self.precise or symbol in held):
                rows[symbol].update(fields)
        for symbol in held.keys()-self.precise.keys():
            if symbol in rows and rows[symbol]["direction"] != "WAIT":
                rows[symbol]["management_direction"] = rows[symbol]["direction"]
                rows[symbol]["direction"] = "WAIT"
        for row in rows.values():
            latest = row.get("available_ms")
            if row["direction"] != "WAIT" and (latest is None or now-latest>=TIMEFRAMES[timeframe]*2):
                row.update(direction="WAIT",reason="missing or stale confirmed candle")
        ranked = sorted(rows.values(),key=lambda r:(r["direction"]=="WAIT",-(r["expected_return"] or 0),-(r["turnover"] or 0),r["symbol"]))
        for index,row in enumerate(ranked,1):
            if row["direction"] != "WAIT":
                row["candidate_rank"] = index
        coarse_scope = self.first.keys() | held.keys()
        precise_scope = self.precise.keys() | held.keys()
        self.tech = {k:v for k,v in self.tech.items() if k[1]==timeframe and k[0] in (precise_scope if k[2]>=900 else coarse_scope)}
        self.deep = {k:v for k,v in self.deep.items() if k[1:]==(timeframe,strategy) and k[0] in precise_scope}
        self.evaluated = {k:v for k,v in self.evaluated.items() if k[1:]==(timeframe,strategy) and k[0] in coarse_scope}
        self.models = {k:v for k,v in self.models.items() if k[1]==timeframe and k[0] in precise_scope}
        self.stats = {"market":len(rows),"eligible":len(eligible),"first":len(self.first),
                      "analyzed":len(self.candidate_details.keys() & self.first.keys()),"second":len(self.shortlist),
                      "precision":len(self.precise),"tradable":sum(r["direction"]!="WAIT" for r in ranked),
                      "held":len(held),"filter_ms":round(first_ms,2),"analysis_ms":round(self.technical_ms,2),
                      "precision_ms":round(self.precision_ms,2),"cached_windows":len(self.tech),
                      "incremental_bars":self.series_appends,"series_rebuilds":self.series_rebuilds}
        return ranked
