"""Async public depth/trade subscription for the current precision shortlist."""

import asyncio
import json
import logging
import time

import requests
from websockets import connect
from websockets.exceptions import WebSocketException

from backend.quant.collector import utc_ms
from backend.quant.public_api import PublicAPI
from backend.quant.storage import save_feed_status
from backend.quant.stream import URL, buffer_message, flush, sample_rest


def args(symbols):
    return [{"instType":"usdt-futures","topic":topic,"symbol":symbol}
            for symbol in sorted(symbols) for topic in ("publicTrade","books5")]


def fallback(runtime,symbols,pending,last_books):
    with requests.Session() as session:
        sample_rest(PublicAPI(session,runtime.budget),symbols,pending,last_books)


async def stream_shortlist(runtime):
    delay = 2
    next_fallback = 0
    last_books = {}
    pending = {"fills":[],"books":[],"liquidations":[]}
    while True:
        if not runtime.funnel.precise:
            await asyncio.sleep(2)
            continue
        try:
            await asyncio.to_thread(runtime.write,save_feed_status,"public_websocket","connecting",utc_ms())
            async with connect(URL,open_timeout=8,close_timeout=3,max_queue=64) as ws:
                subscribed = set()
                liquidation = False
                acknowledgements = set()
                ack_deadline = None
                ping_due = time.monotonic()+30
                flush_due = time.monotonic()+1
                update_due = 0
                pong_deadline = None
                while True:
                    now = time.monotonic()
                    if pong_deadline is not None and now >= pong_deadline:
                        raise TimeoutError("Bitget public websocket pong timed out")
                    if acknowledgements and now >= ack_deadline:
                        raise TimeoutError("Bitget subscription confirmation timed out")
                    if now >= ping_due:
                        await ws.send("ping")
                        ping_due,pong_deadline = now+30,now+10
                    desired = set(runtime.funnel.precise)
                    want_liquidation = bool(desired) and runtime.logic()[1] == "liquidations"
                    if now >= update_due and not acknowledgements and (desired != subscribed or want_liquidation != liquidation):
                        groups = {"unsubscribe":args(subscribed-desired),"subscribe":args(desired-subscribed)}
                        if want_liquidation != liquidation:
                            groups["subscribe" if want_liquidation else "unsubscribe"].append(
                                {"instType":"usdt-futures","topic":"liquidation"})
                        for op,topics in groups.items():
                            if topics:
                                await ws.send(json.dumps({"op":op,"args":topics}))
                                acknowledgements.update((op,a["topic"],a.get("symbol")) for a in topics)
                                runtime.websocket_messages += 1
                        subscribed = desired
                        liquidation = want_liquidation
                        ack_deadline = now+20
                        update_due = now+30
                    if now >= flush_due or sum(map(len,pending.values())) >= 2000:
                        if any(pending.values()):
                            await asyncio.to_thread(runtime.write,flush,pending)
                        flush_due = now+1
                    try:
                        raw = await asyncio.wait_for(ws.recv(),timeout=1)
                    except TimeoutError:
                        continue
                    if raw == "pong":
                        pong_deadline = None
                        if not acknowledgements:
                            await asyncio.to_thread(runtime.write,save_feed_status,"public_websocket","connected",utc_ms())
                        continue
                    message = json.loads(raw)
                    event,arg = message.get("event"),message.get("arg",{})
                    if event == "error":
                        raise RuntimeError(message.get("msg","Bitget subscription error"))
                    if event in {"subscribe","unsubscribe"}:
                        acknowledgements.discard((event,arg.get("topic"),arg.get("symbol")))
                        if not acknowledgements:
                            delay = 2
                            await asyncio.to_thread(runtime.write,save_feed_status,"public_websocket","connected",utc_ms())
                    elif arg.get("symbol") in subscribed or (liquidation and arg.get("topic") == "liquidation"):
                        try:
                            if arg.get("topic") == "liquidation":
                                message["data"] = [row for row in message.get("data",[]) if row.get("symbol") in subscribed]
                            buffer_message(message,pending,last_books)
                        except (KeyError,TypeError,ValueError):
                            logging.debug("Ignored incomplete public trade or depth snapshot")
        except (WebSocketException,OSError,RuntimeError,ValueError) as error:
            await asyncio.to_thread(runtime.write,save_feed_status,"public_websocket","reconnecting",utc_ms())
            logging.warning("Precision websocket reconnect scheduled: %s",error)
            if time.monotonic()>=next_fallback and runtime.funnel.precise:
                next_fallback = time.monotonic()+60
                await asyncio.to_thread(fallback,runtime,set(runtime.funnel.precise),pending,last_books)
        finally:
            if any(pending.values()):
                await asyncio.to_thread(runtime.write,flush,pending)
        await asyncio.sleep(delay)
        delay = min(delay*2,60)
