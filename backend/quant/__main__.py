import argparse
import logging
import time
from contextlib import closing
from pathlib import Path

import requests

from backend.config import DATA_DIR
from backend.quant.collector import FAILURES, collect, discover, utc_ms
from backend.quant.public_api import PublicAPI, TIMEFRAMES
from backend.quant.storage import connect, prune
from backend.quant.stream import run_stream


def bounded(low, high):
    def parse(value):
        value = int(value)
        if not low <= value <= high:
            raise argparse.ArgumentTypeError(f"Use an integer from {low} to {high}")
        return value
    return parse


def main():
    parser = argparse.ArgumentParser(description="Bitget public futures research data collector")
    parser.add_argument("--db", type=Path, default=DATA_DIR / "quant_market.db")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("universe", help="Refresh the perpetual contract catalog")
    for name in ("backfill", "watch"):
        command = commands.add_parser(name)
        command.add_argument("--symbols", nargs="+", default=[])
        command.add_argument("--timeframes", nargs="+", choices=TIMEFRAMES, default=list(TIMEFRAMES))
        command.add_argument("--days", type=bounded(1, 3650), default=1)
        command.add_argument("--retention-days", type=bounded(1, 365), default=3)
        if name == "backfill":
            command.add_argument("--derivatives", action="store_true")
            command.add_argument("--liquidation-pages", type=bounded(0, 1000), default=0)
            command.add_argument("--fill-pages", type=bounded(0, 1000), default=0)
        else:
            command.add_argument("--interval", type=bounded(30, 86400), default=300)
            command.add_argument("--tickers-only", action="store_true")
    stream = commands.add_parser("stream")
    stream.add_argument("--symbols", nargs="+", default=[])
    stream.add_argument("--liquidations", action="store_true")
    stream.add_argument("--retention-days", type=bounded(1, 365), default=3)
    args = parser.parse_args()
    symbols = {symbol.upper() for symbol in getattr(args, "symbols", [])}
    if args.command == "stream" and (len(symbols) > 20 or not (symbols or args.liquidations)):
        parser.error("stream requires 1–20 symbols or --liquidations")
    if args.command == "backfill" and args.fill_pages and not 1 <= len(symbols) <= 20:
        parser.error("--fill-pages requires 1–20 explicit symbols")
    logging.basicConfig(level=logging.INFO, format="%(asctime)sZ %(levelname)s %(message)s")
    logging.Formatter.converter = time.gmtime

    try:
        with closing(requests.Session()) as session, connect(args.db) as db:
            api = PublicAPI(session)
            if args.command == "universe":
                active = discover(api, db)
                print(f"{len(active)} active USDT perpetuals")
                print(" ".join(sorted(active)))
                return 0
            if args.command == "stream":
                active = {row["symbol"] for row in api.contracts() if row["symbolStatus"] == "normal"}
                if symbols - active:
                    raise ValueError(f"Inactive or unknown symbols: {', '.join(sorted(symbols - active))}")
                run_stream(db, symbols, args.liquidations, args.retention_days, api)
                return 0
            if args.command == "backfill":
                prune(db, utc_ms(), args.retention_days)
                return int(bool(collect(
                    api, db, symbols, args.timeframes, args.days,
                    derivatives=args.derivatives, liquidation_pages=args.liquidation_pages,
                    fill_pages=args.fill_pages, retention_days=args.retention_days,
                )))
            while True:
                started = time.monotonic()
                try:
                    timeframes = () if args.tickers_only else args.timeframes
                    collect(api, db, symbols, timeframes, args.days, recent=True)
                    prune(db, utc_ms(), args.retention_days)
                except FAILURES:
                    logging.exception("Watch sweep failed")
                time.sleep(max(0, args.interval - (time.monotonic() - started)))
    except KeyboardInterrupt:
        return 130
    except FAILURES as exc:
        logging.error("%s", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
