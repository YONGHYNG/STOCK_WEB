import logging
import math
import time

import requests

from backend.config import API_TIMEOUT_SECONDS, BITGET_REST_BASE, PRODUCT_TYPE

TIMEFRAMES = {"1m": 60_000, "5m": 300_000, "15m": 900_000, "1H": 3_600_000}
DAY_MS = 86_400_000


def number(value):
    if value in (None, ""):
        return None
    result = float(value)
    if not math.isfinite(result):
        raise ValueError("Non-finite market value")
    return result


class PublicAPI:
    def __init__(self, session, budget=None):
        self.session = session
        self.next_request = 0.0
        self.budget = budget

    def _get(self, path, params):
        for attempt in range(4):
            if self.budget is None:
                time.sleep(max(0, self.next_request - time.monotonic()))
                self.next_request = time.monotonic() + 0.25
            else:
                self.budget.wait(path)
            retry_after = 0
            try:
                response = self.session.get(
                    BITGET_REST_BASE + path, params=params, timeout=API_TIMEOUT_SECONDS
                )
                if response.status_code == 429:
                    retry_after = response.headers.get("Retry-After", "")
                    retry_after = int(retry_after) if retry_after.isdecimal() else 0
                    if self.budget is not None:
                        self.budget.cooldown(max(retry_after, 2 ** attempt))
                response.raise_for_status()
                payload = response.json()
                if payload["code"] == "00000":
                    return payload["data"]
                raise RuntimeError(f"Bitget {path}: {payload['code']} {payload.get('msg')}")
            except requests.HTTPError as exc:
                status = exc.response.status_code
                if status != 429 and status < 500:
                    raise
                error = exc
            except (requests.ConnectionError, requests.Timeout) as exc:
                error = exc
            if attempt == 3:
                raise error
            logging.warning("Retrying %s: %s", path, error)
            time.sleep(max(retry_after, 2 ** attempt))

    def classic(self, endpoint, **params):
        return self._get("/api/v2/mix/market/" + endpoint, {"productType": PRODUCT_TYPE, **params})

    def uta(self, endpoint, **params):
        return self._get("/api/v3/market/" + endpoint, params)

    def contracts(self):
        rows = self.classic("contracts")
        perpetuals = [row for row in rows if row["quoteCoin"] == "USDT" and row["symbolType"] == "perpetual"]
        if not perpetuals:
            raise RuntimeError("Bitget returned an empty contract catalog")
        return perpetuals

    def candles(self, symbol, timeframe, start, end):
        return self.classic(
            "history-candles", symbol=symbol, granularity=timeframe, limit=200,
            startTime=start - TIMEFRAMES[timeframe], endTime=end,
        )
