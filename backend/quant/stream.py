import json
import logging
import time

from websockets.exceptions import WebSocketException
from websockets.sync.client import connect

from backend.quant.collector import FAILURES, utc_ms
from backend.quant.public_api import number
from backend.quant.storage import prune, save_feed_status

URL = "wss://ws.bitget.com/v3/ws/public"


def buffer_message(message, pending, last_books):
    arg = message.get("arg", {})
    topic, symbol = arg.get("topic"), arg.get("symbol")
    for row in message.get("data", []):
        if topic == "publicTrade":
            pending["fills"].append(
                (symbol, row["i"], int(row["T"]), row["S"], number(row["p"]), number(row["v"]))
            )
        elif topic == "books5" and message.get("action") == "snapshot":
            stamp = int(row["ts"])
            if stamp // 1000 <= last_books.get(symbol, -1):
                continue
            bids, asks = row["b"], row["a"]
            pending["books"].append((
                symbol, stamp, json.dumps(bids), json.dumps(asks),
                sum(float(level[1]) for level in bids), sum(float(level[1]) for level in asks),
            ))
            last_books[symbol] = stamp // 1000
        elif topic == "liquidation":
            pending["liquidations"].append(
                ("ws_quote", row["symbol"], int(row["ts"]), row["side"], number(row["price"]), number(row["amount"]))
            )


def flush(db, pending):
    with db:
        db.executemany("INSERT OR IGNORE INTO fills VALUES (?, ?, ?, ?, ?, ?)", pending["fills"])
        db.executemany("INSERT OR IGNORE INTO books VALUES (?, ?, ?, ?, ?, ?)", pending["books"])
        db.executemany("INSERT OR IGNORE INTO liquidations VALUES (?, ?, ?, ?, ?, ?)", pending["liquidations"])
    for rows in pending.values():
        rows.clear()


def sample_rest(api, symbols, pending, last_books):
    for symbol in sorted(symbols):
        try:
            rows = api.uta("fills", category="USDT-FUTURES", symbol=symbol, limit=100)
            pending["fills"].extend(
                (symbol, row["execId"], int(row["ts"]), row["side"], number(row["price"]), number(row["size"]))
                for row in rows
            )
        except FAILURES:
            logging.exception("REST fallback fills failed for %s", symbol)
        try:
            book = api.uta("orderbook", category="USDT-FUTURES", symbol=symbol, limit=5)
            buffer_message({"arg": {"topic": "books5", "symbol": symbol},
                            "action": "snapshot", "data": [book]}, pending, last_books)
        except FAILURES:
            logging.exception("REST fallback order book failed for %s", symbol)


def run_stream(db, symbols, liquidation, retention_days, api=None):
    args = [{"instType": "usdt-futures", "topic": topic, "symbol": symbol}
            for symbol in sorted(symbols) for topic in ("publicTrade", "books5")]
    if liquidation:
        args.append({"instType": "usdt-futures", "topic": "liquidation"})
    pending = {"fills": [], "books": [], "liquidations": []}
    last_books = dict(db.execute("SELECT symbol, MAX(timestamp) / 1000 FROM books GROUP BY symbol"))
    next_prune = 0.0
    delay = 2
    while True:
        started = time.monotonic()
        save_feed_status(db, "public_websocket", "connecting", utc_ms())
        try:
            with connect(URL, open_timeout=8, close_timeout=3, max_queue=64) as ws:
                ws.send(json.dumps({"op": "subscribe", "args": args}))
                next_ping = time.monotonic() + 30
                next_flush = time.monotonic() + 1
                pong_deadline = None
                acknowledgements = {(arg["topic"], arg.get("symbol")) for arg in args}
                while True:
                    now = time.monotonic()
                    if acknowledgements and now - started > 20:
                        raise TimeoutError(f"Missing subscriptions: {acknowledgements}")
                    if pong_deadline is not None and now >= pong_deadline:
                        raise TimeoutError("Bitget pong timed out")
                    if now >= next_ping:
                        ws.send("ping")
                        next_ping, pong_deadline = now + 30, now + 10
                    if now >= next_flush or sum(map(len, pending.values())) >= 2000:
                        flush(db, pending)
                        next_flush = now + 1
                    if now >= next_prune:
                        prune(db, utc_ms(), retention_days)
                        next_prune = now + 3600
                    try:
                        raw = ws.recv(timeout=1)
                    except TimeoutError:
                        continue
                    if raw == "pong":
                        pong_deadline = None
                        if not acknowledgements:
                            save_feed_status(db, "public_websocket", "connected", utc_ms())
                        continue
                    message = json.loads(raw)
                    if message.get("event") == "error":
                        raise RuntimeError(f"Subscription error: {message}")
                    if message.get("event") == "subscribe":
                        arg = message["arg"]
                        acknowledgements.discard((arg["topic"], arg.get("symbol")))
                        if not acknowledgements:
                            save_feed_status(db, "public_websocket", "connected", utc_ms())
                            logging.info("Bitget stream subscriptions active")
                    try:
                        buffer_message(message, pending, last_books)
                    except (KeyError, TypeError, ValueError) as exc:
                        logging.warning("Skipping malformed WebSocket market data: %s", exc)
        except (WebSocketException, OSError, RuntimeError, ValueError) as exc:
            save_feed_status(db, "public_websocket", "reconnecting", utc_ms())
            if time.monotonic() - started >= 60:
                delay = 2
            logging.warning("Bitget stream disconnected, data may be missing. Retry in %ss: %s", delay, exc)
            if api is not None and symbols:
                sample_rest(api, symbols, pending, last_books)
        except KeyboardInterrupt:
            save_feed_status(db, "public_websocket", "stopped", utc_ms())
            raise
        finally:
            flush(db, pending)
        now = time.monotonic()
        if now >= next_prune:
            prune(db, utc_ms(), retention_days)
            next_prune = now + 3600
        time.sleep(delay)
        delay = min(delay * 2, 60)
