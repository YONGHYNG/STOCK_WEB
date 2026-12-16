"""Async scheduling and shared public API budget for the dashboard."""

import asyncio
import json
import os
import sys
import logging
import sqlite3
import time
from collections import Counter
from contextlib import closing
from dataclasses import asdict
from threading import Lock

import psutil
import requests

from backend.quant import aura
from backend.quant.collector import FAILURES, sync_candles, sync_funding, utc_ms
from backend.quant.funnel import Funnel, PipelineSettings, liquid, ticker_row
from backend.quant.paper import cycle, positions_open
from backend.quant.pipeline_stream import stream_shortlist
from backend.quant.public_api import DAY_MS, TIMEFRAMES, PublicAPI
from backend.quant.storage import persist_tickers, prune, save_universe, ticker_values
from backend.quant.strategies import warmup
from backend.quant.terminal_data import enrich_changes


class RequestBudget:
    def __init__(self):
        self.lock = Lock()
        self.next = 0
        self.blocked_until = 0
        self.counts = Counter()

    def wait(self,path):
        while True:
            with self.lock:
                now = time.monotonic()
                delay = max(self.next,self.blocked_until)-now
                if delay<=0:
                    self.next = now+.30
                    self.counts[path.rsplit("/",1)[-1]] += 1
                    return
            time.sleep(min(delay,.30))

    def cooldown(self,seconds):
        with self.lock:
            self.blocked_until = max(self.blocked_until,time.monotonic()+seconds)

    def totals(self):
        with self.lock:
            return dict(self.counts)


class MarketPipeline:
    def __init__(self,path,*,auto_collect,enabled,logic):
        self.path = path
        self.auto_collect = auto_collect
        self.enabled = enabled
        self.logic = logic
        self.tasks = []
        self.budget = RequestBudget()
        self.funnel = Funnel()
        self.market = {}
        self.contracts = set()
        self.held = {}
        self.options = PipelineSettings()
        self.snapshot = {"rows":[],"status":"starting","timestamp":None}
        self.collection = {"tickers":"starting" if auto_collect else "external","candles":"starting" if auto_collect else "external"}
        self.market_ms = 0
        self.last_market_ms = 0
        self.websocket_messages = 0
        self.process = psutil.Process()
        self.process.cpu_percent()
        self.measurements = {}
        self.model_dir = path.parent / "quant_models"
        self.train_requested = False
        self.model_status = {"state": "idle", "message": "", "started_ms": None, "finished_ms": None}

    def write(self, operation, *args):
        with closing(sqlite3.connect(self.path,timeout=15)) as db:
            return operation(db,*args)

    def start(self, db):
        saved = db.execute("SELECT configuration FROM quant_pipeline_settings WHERE id=1").fetchone()
        if saved:
            self.options = PipelineSettings(**json.loads(saved[0]))
        self.contracts = {s for s, in db.execute("SELECT symbol FROM contracts WHERE active=1")}
        self.market = self._stored_tickers(db)
        self.held = positions_open(db) if self.enabled else {}
        try:
            self.funnel.aura = aura.load_latest(db)
        except Exception:
            logging.exception("Stored AURA model could not be loaded")
        coroutines = [self.scan_loop(),self.paper_loop(),self.model_loop(),self.score_loop()] if self.enabled else [
            self.scan_loop(),self.model_loop(),self.score_loop()]
        if self.auto_collect:
            coroutines.extend([self.market_loop(),self.candle_loop(),stream_shortlist(self)])
            if self.enabled:
                coroutines.append(self.funding_loop())
        self.tasks = [asyncio.create_task(job) for job in coroutines]

    async def close(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks,return_exceptions=True)

    def configure(self, options):
        def save(db, options):
            with db:
                db.execute("INSERT OR REPLACE INTO quant_pipeline_settings VALUES (1,?)",(json.dumps(asdict(options)),))
        self.write(save,options)
        self.options = options

    @staticmethod
    def _stored_tickers(db):
        return {row[0]:row for row in db.execute("""
          SELECT t.* FROM contracts c JOIN tickers t ON c.symbol=t.symbol AND
          t.timestamp=(SELECT MAX(timestamp) FROM tickers WHERE symbol=c.symbol) WHERE c.active=1
        """)}

    async def market_loop(self):
        catalog_due = archive_due = prune_due = 0
        with requests.Session() as session:
            api = PublicAPI(session,self.budget)
            while True:
                started = time.monotonic()
                now = utc_ms()
                try:
                    if now>=catalog_due:
                        contracts = await asyncio.to_thread(api.contracts)
                        active = await asyncio.to_thread(self.write,save_universe,contracts,utc_ms())
                        self.contracts = set(active)
                        catalog_due = now+300_000
                    raw = await asyncio.to_thread(api.classic,"tickers")
                    latest = {}
                    for item in raw:
                        if item.get("symbol") in self.contracts or item.get("symbol") in self.held:
                            try:
                                value = ticker_values(item)
                            except (KeyError,TypeError,ValueError):
                                continue
                            latest[value[0]] = value
                    self.market = latest
                    self.last_market_ms = utc_ms()
                    self.market_ms = (time.monotonic()-started)*1000
                    archive = now>=archive_due
                    deep = set(self.funnel.precise)|set(self.held)
                    values = [v for symbol,v in latest.items() if archive or symbol in deep]
                    if values:
                        await asyncio.to_thread(self.write,persist_tickers,values)
                    if archive:
                        archive_due = now+60_000
                    self.collection["tickers"] = "ready"
                    if now>=prune_due:
                        await asyncio.to_thread(self.write,prune,now,3)
                        prune_due = now+3_600_000
                except (*FAILURES,sqlite3.Error):
                    self.collection["tickers"] = "error"
                    logging.exception("Bulk market snapshot failed")
                await asyncio.sleep(max(.05,self.options.market_seconds-(time.monotonic()-started)))

    def _scan(self, market, held, now, config, frame, strategy, risk, stage2, stage3):
        with closing(sqlite3.connect(self.path,timeout=15)) as db:
            db.execute("BEGIN")
            if not self.auto_collect:
                market = self._stored_tickers(db)
            else:
                market = {symbol:value for symbol,value in market.items() if symbol in self.contracts}
            rows = self.funnel.scan(db,market.values(),held,now,config,timeframe=frame,
                                    strategy=strategy,settings=risk,stage2=stage2,stage3=stage3)
            enrich_changes(db,rows,now)
        return rows

    async def scan_loop(self):
        analysis_due = precision_due = 0
        previous = None
        while True:
            now = utc_ms()
            frame,strategy,risk = self.logic()
            options = self.options
            changed = previous != (frame,strategy,options)
            try:
                stage2 = now>=analysis_due or changed
                stage3 = now>=precision_due or changed
                rows = await asyncio.to_thread(self._scan,self.market,self.held,now,options,frame,strategy,risk,stage2,stage3)
                if stage2:
                    analysis_due = now+options.analysis_seconds*1000
                if stage3:
                    precision_due = now+options.precision_seconds*1000
                previous = (frame,strategy,options)
                self.snapshot = {**self.snapshot,"rows":rows,"timestamp":now,"status":"ready",
                                 "scanned_strategy":strategy,"scanned_timeframe":frame}
                self.measurements = {"cpu_percent":self.process.cpu_percent(),
                                     "memory_mib":round(self.process.memory_info().rss/1024**2,2)}
            except Exception:
                logging.exception("Staged scan failed")
                self.snapshot = {**self.snapshot,"status":"error"}
            await asyncio.sleep(min(options.market_seconds,options.analysis_seconds,options.precision_seconds))

    async def candle_loop(self):
        attempted = {}
        with requests.Session() as session:
            api = PublicAPI(session,self.budget)
            while True:
                frame,strategy,_ = self.logic()
                limit = self.options
                first = [*self.funnel.first,*self.held]
                precise = set(self.funnel.precise)
                candidates = list(dict.fromkeys([*self.held,*self.funnel.precise,*first]))[:limit.first_limit+len(self.held)]
                depth = warmup(strategy)+24
                jobs = [(s,frame,max(900 if s in precise else 120,depth)) for s in candidates]
                jobs.extend((s,other,30) for s in candidates if s in precise or s in self.held
                            for other in TIMEFRAMES if other!=frame)
                if not jobs:
                    await asyncio.sleep(2)
                    continue
                self.collection["candles"] = "collecting"
                allowed = {(s,t) for s,t,_ in jobs}
                attempted = {key: val for key,val in attempted.items() if key in allowed}
                failures = 0
                for s,t,depth in jobs:
                    step = TIMEFRAMES[t]
                    now = utc_ms()
                    cutoff = now//step*step
                    last = attempted.get((s,t))
                    if last and last[0]==cutoff and last[1]>=depth and now<last[2]:
                        continue
                    if s not in self.funnel.first and s not in self.funnel.precise and s not in self.held:
                        continue
                    try:
                        ready = await asyncio.to_thread(self.write,refresh_candles,api,s,t,cutoff,depth)
                        attempted[s,t] = (cutoff,depth,cutoff+step if ready else now+30_000)
                    except (*FAILURES,sqlite3.Error):
                        failures += 1
                        attempted[s,t] = (cutoff,depth,now+30_000)
                        logging.exception("Candidate candle refresh failed for %s %s",s,t)
                self.collection["candles"] = "partial" if failures else "ready"
                await asyncio.sleep(2)

    async def funding_loop(self):
        with requests.Session() as session:
            api = PublicAPI(session,self.budget)
            while True:
                now = utc_ms()
                for symbol,position in self.held.items():
                    try:
                        await asyncio.to_thread(self.write,sync_funding,api,symbol,max(position["opened"],now-3*DAY_MS))
                    except (*FAILURES,sqlite3.Error):
                        logging.warning("Funding refresh failed for %s",symbol)
                await asyncio.sleep(300)

    async def _train(self, now):
        """Train in a child process so the scanner's thread limits and the GIL do not slow it down."""
        _, _, risk = self.logic()
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "backend.quant.aura", "--db", str(self.path), "--now", str(now),
            "--minimum-turnover", str(risk.minimum_turnover), "--models", str(self.model_dir),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        tail = []
        while line := await process.stdout.readline():
            text = line.decode("utf-8", "replace").strip()
            if text.startswith("PROGRESS "):
                self.model_status["message"] = text[9:]
            elif text:
                tail = (tail + [text])[-5:]
        if await process.wait() != 0:
            raise RuntimeError(" / ".join(tail) or "training process failed")
        return await asyncio.to_thread(self._load_latest)

    def _load_latest(self):
        # A connection belongs to the thread that opened it, so open it inside the worker thread.
        with closing(sqlite3.connect(self.path, timeout=30)) as db:
            return aura.load_latest(db)

    def _record(self, run, forecasts, now):
        with closing(sqlite3.connect(self.path, timeout=15)) as db:
            if forecasts:
                aura.record(db, run, forecasts)
            aura.resolve(db, now)

    async def score_loop(self):
        """Record each new bar's AURA forecasts and score matured ones, independent of training."""
        recorded = None
        while True:
            try:
                _, strategy, _ = self.logic()
                run = self.funnel.aura
                if run is not None and strategy == "aura_ml" and self.funnel.aura_key and self.funnel.aura_key != recorded:
                    recorded = self.funnel.aura_key
                    await asyncio.to_thread(self._record, run, dict(self.funnel.aura_forecasts), utc_ms())
                elif run is not None:
                    await asyncio.to_thread(self._record, run, {}, utc_ms())
            except Exception:
                logging.exception("AURA scoring failed")
            await asyncio.sleep(20)

    async def model_loop(self):
        """Retrain the AURA forecaster while aura_ml is active (or on request)."""
        while True:
            try:
                frame, strategy, _ = self.logic()
                run, now = self.funnel.aura, utc_ms()
                stale = run is None or now - run.trained_ms >= aura.RETRAIN_HOURS * 3_600_000
                # After a failure wait 30 minutes before the automatic retry; a manual request always runs.
                retry = self.model_status["state"] != "failed" or now - (self.model_status["finished_ms"] or 0) > 1_800_000
                if self.train_requested or (strategy == "aura_ml" and stale and retry):
                    self.train_requested = False
                    self.model_status.update(state="training", message="데이터 준비 중", started_ms=now)
                    run = await self._train(now)
                    self.funnel.aura = run
                    self.funnel.evaluated = {}
                    self.model_status.update(state="ready", finished_ms=utc_ms(),
                                             message=f"모델 #{run.model_id} {run.forecaster.kind} · {run.horizon}봉 · {run.report['seconds']}초")
            except Exception as exc:
                logging.exception("AURA model loop failed")
                self.model_status.update(state="failed", finished_ms=utc_ms(), message=str(exc)[:200])
            await asyncio.sleep(30)

    def _paper(self, db, now, candidates):
        decisions = cycle(db,candidates,now,missing_quote_fallback=not self.auto_collect)
        return decisions, positions_open(db)

    async def paper_loop(self):
        while True:
            try:
                snapshot = self.snapshot
                now = utc_ms()
                candidates = []
                frame,strategy,risk = self.logic()
                current = (snapshot.get("scanned_timeframe"),snapshot.get("scanned_strategy"))==(frame,strategy)
                for row in snapshot["rows"]:
                    if row["direction"]=="WAIT" and row["symbol"] not in self.held:
                        continue
                    values = self.market.get(row["symbol"])
                    fresh = dict(row)
                    if values:
                        _,stamp,price,turnover,_,bid,ask,spread,bid_size,ask_size,*_ = values
                        fresh.update(timestamp=stamp,price=price,turnover=turnover,bid=bid,ask=ask,
                                     spread_bps=spread,bid_size=bid_size,ask_size=ask_size)
                    if self.auto_collect and (values is None or now-values[1]>self.options.market_seconds*3000):
                        continue
                    if row["symbol"] not in self.held and (not current or snapshot.get("status")!="ready"
                            or not row.get("available_ms") or now-row["available_ms"]>=TIMEFRAMES[frame]*2
                            or not liquid({**row,**fresh},now,risk,self.options.market_seconds*3000)):
                        continue
                    candidates.append(fresh)
                covered = {row["symbol"] for row in candidates}
                for symbol in self.held.keys()-covered:
                    if symbol in self.market and (not self.auto_collect or
                                                   now-self.market[symbol][1]<=self.options.market_seconds*3000):
                        _,stamp,price,turnover,_,bid,ask,spread,*_ = self.market[symbol]
                        candidates.append(dict(symbol=symbol,timestamp=stamp,price=price,turnover=turnover,bid=bid,
                                               ask=ask,spread_bps=spread,direction="WAIT",reason="held monitoring"))
                if candidates or self.held:
                    decisions,self.held = await asyncio.to_thread(self.write,self._paper,now,candidates)
                    self.snapshot = {**self.snapshot,"decisions":decisions}
            except Exception:
                logging.exception("Paper risk cycle failed")
            await asyncio.sleep(self.options.market_seconds)

    def metrics(self):
        calls = self.budget.totals()
        return {**self.funnel.stats,**self.measurements,"market_ms":round(self.market_ms,2),
                "market":sum(s in self.contracts for s in self.market) if self.auto_collect else self.funnel.stats.get("market",0),
                "market_timestamp":self.last_market_ms or None,
                "rest_calls":sum(calls.values()),"rest_by_endpoint":calls,"ws_messages":self.websocket_messages,
                "held":len(self.held),"settings":asdict(self.options)}

    def public_snapshot(self):
        original = self.snapshot
        if not self.auto_collect:
            return original
        market, active = self.market, self.contracts
        _, strategy, risk = self.logic()
        now = utc_ms()
        rows = []
        for row in original["rows"]:
            values = market.get(row["symbol"])
            if values is None or row["symbol"] not in active:
                continue
            _,stamp,price,turnover,change,bid,ask,spread,bid_size,ask_size,oi,funding = values
            current = {**row,"timestamp":stamp,"price":price,"turnover":turnover,"change_24h":change,
                       "bid":bid,"ask":ask,"spread_bps":spread,"bid_size":bid_size,"ask_size":ask_size,
                       "open_interest":oi,"funding_rate":funding}
            if row["direction"]!="WAIT" and not liquid(current,now,risk,self.options.market_seconds*3000):
                current.update(direction="WAIT",candidate_rank=None,reason="liquidity or spread filter")
            rows.append(current)
        covered = {row["symbol"] for row in rows}
        rows.extend(ticker_row(values,strategy) for symbol,values in market.items() if symbol in active and symbol not in covered)
        return {**original,"rows":rows}


def refresh_candles(db, api, symbol, frame, cutoff, depth):
    step = TIMEFRAMES[frame]
    start = ((cutoff - (depth+34)*step)//DAY_MS)*DAY_MS if frame in ("5m","15m","1H") else cutoff-(depth+34)*step
    latest, count = db.execute("SELECT MAX(timestamp),COUNT(*) FROM candles WHERE symbol=? AND timeframe=? AND timestamp>=? AND timestamp<?",
                               (symbol,frame,start,cutoff)).fetchone()
    if latest != cutoff-step:
        sync_candles(api,db,symbol,frame,max(start,cutoff-40*step),cutoff)
    if count < depth and start < cutoff-40*step:
        sync_candles(api,db,symbol,frame,start,cutoff-40*step)
    return db.execute("SELECT 1 FROM candles WHERE symbol=? AND timeframe=? AND timestamp=?",
                      (symbol,frame,cutoff-step)).fetchone() is not None
