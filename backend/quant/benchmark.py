"""Compare scanners on the same frozen input without making exchange calls."""

import argparse
import json
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing
from pathlib import Path
from statistics import median
from threading import Event, Thread
from time import perf_counter

import psutil

from backend.quant.backtest import Settings
from backend.quant.funnel import Funnel, PipelineSettings
from backend.quant.scanner import scan
from backend.quant.storage import connect


def fixture(path):
    now = 1_800_000_000_000
    step = 300_000
    with connect(path) as db, db:
        for i in range(922):
            symbol = f"REPLAY{i:04d}USDT"
            db.execute("INSERT INTO contracts VALUES (?,'normal',1,?,?,NULL,'{}')",(symbol,now,now))
            turnover = 15_000_000-i*25_000 if i<160 else 750_000
            db.execute("INSERT INTO tickers VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                       (symbol,now,100,turnover,0,99.98,100.02,4,20,20,200,0))
            slope = (1 if i%2 else -1)*.08 if i%3 else 0
            db.executemany("INSERT INTO candles VALUES (?,?,?,?,?,?,?,?,?)",
                           ((symbol,"5m",now-(120-j)*step,close,close+.2,close-.2,close,100,100*close)
                            for j in range(120) if (close := 100+slope*j)))


def worker(path,mode,repeats):
    with closing(sqlite3.connect(path)) as db:
        now, = db.execute("SELECT MAX(timestamp) FROM tickers").fetchone()
        quotes = list(db.execute("""
            SELECT t.* FROM contracts c JOIN tickers t ON t.symbol=c.symbol AND
            t.timestamp=(SELECT MAX(timestamp) FROM tickers WHERE symbol=c.symbol) WHERE c.active=1
        """))
        funnel = Funnel()
        process = psutil.Process()
        peak = [process.memory_info().rss]
        stop = Event()

        def sample():
            while not stop.wait(.01):
                peak[0] = max(peak[0],process.memory_info().rss)

        monitor = Thread(target=sample,daemon=True)
        monitor.start()
        times = []
        try:
            for _ in range(repeats):
                start = perf_counter()
                if mode=="before":
                    rows = scan(db,now)
                else:
                    rows = funnel.scan(db,quotes,{},now,PipelineSettings(),timeframe="5m",
                                       strategy="momentum",settings=Settings())
                times.append((perf_counter()-start)*1000)
        finally:
            stop.set()
            monitor.join()
        return {
            "milliseconds":round(median(times),2),"cold_ms":round(times[0],2),
            "warm_ms":round(median(times[1:]),2) if len(times)>1 else None,
            "peak_rss_mib":round(max(peak[0],process.memory_info().rss)/1024**2,2),
            "signals":{row["symbol"]:row["direction"] for row in rows if row["direction"]!="WAIT"},
            "filtered_reasons":{row["symbol"]:row["reason"] for row in rows if row["direction"]=="WAIT"},
            "stage_counts":funnel.stats,"market":len(rows),"replay_exchange_calls":0,
        }


def compare_benchmark(path,repeats):
    results = {}
    for mode in ("before","after"):
        output = subprocess.check_output([sys.executable,"-m","backend.quant.benchmark","--db",str(path),
                                          "--worker",mode,"--repeats",str(repeats)],text=True)
        results[mode] = json.loads(output)
    before,after = results["before"],results["after"]
    baseline,staged = before.pop("signals"),after.pop("signals")
    after_reasons = after.pop("filtered_reasons")
    before.pop("filtered_reasons")
    out = {"same_direction":sum(staged.get(s)==side for s,side in baseline.items()),
           "omitted_by_reason":{},"different_direction":sum(s in staged and staged[s]!=side for s,side in baseline.items()),
           "additional":len(staged.keys()-baseline.keys()),"baseline_signals":len(baseline),"staged_signals":len(staged)}
    for symbol in baseline.keys()-staged.keys():
        reason = after_reasons.get(symbol,"missing row")
        out["omitted_by_reason"][reason] = out["omitted_by_reason"].get(reason,0)+1
    return {**results,"signal_comparison":out,
            "request_plan":{"cold_candle_symbol_timeframe_pairs_before":before["market"]*4,
                            "cold_candle_symbol_timeframe_pairs_after_max_without_positions":100+10*3,
                            "catalog_and_ticker_before_per_paired_worker_cycles":4,
                            "catalog_and_ticker_after_per_minute_steady_calls":12,
                            "catalog_and_ticker_after_per_five_minute_calls":61}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db",type=Path)
    parser.add_argument("--repeats",type=int,default=3)
    parser.add_argument("--worker",choices=("before","after"),help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.repeats<1:
        parser.error("Repeats must be positive")
    if args.worker:
        result = worker(args.db,args.worker,args.repeats)
    elif args.db:
        with tempfile.TemporaryDirectory() as temp:
            snapshot = Path(temp)/"snapshot.db"
            uri = args.db.resolve().as_uri()+"?mode=ro"
            with closing(sqlite3.connect(uri,uri=True)) as source, closing(sqlite3.connect(snapshot)) as frozen:
                source.backup(frozen)
            result = compare_benchmark(snapshot,args.repeats)
    else:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)/"replay.db"
            fixture(path)
            result = compare_benchmark(path,args.repeats)
    print(json.dumps(result,ensure_ascii=True))


if __name__ == "__main__":
    main()
