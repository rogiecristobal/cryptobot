"""
Public Bitunix futures candles. No API keys needed (used by the worker and the replay).

GET /api/v1/futures/market/kline
  symbol, interval (4h), endTime (ms, exclusive), limit (max 200),
  type LAST_PRICE. Rows come newest first; `time` is the candle's open time.
  The newest row can be the candle still forming, so callers keep only
  closed candles.
"""
import logging
import os
import time
from typing import List, Optional

import certifi
import requests

from ttr.strategy import CANDLE_MS, Candle, is_closed

log = logging.getLogger("ttr.market")

BASE_URL = "https://fapi.bitunix.com"
KLINE_MAX = 200


class MarketError(Exception):
    pass


def new_session() -> requests.Session:
    s = requests.Session()
    # Same CA handling as the bot's config.py (Termux can lose SSL_CERT_FILE).
    ca = os.environ.get("SSL_CERT_FILE")
    s.verify = ca if ca and os.path.isfile(ca) else certifi.where()
    return s


def _get(session: requests.Session, path: str, params: dict, attempts: int = 4):
    """Public GET with backoff on network errors and rate limits."""
    delay = 1.0
    for attempt in range(attempts):
        try:
            resp = session.get(BASE_URL + path, params=params, timeout=20)
            resp.raise_for_status()
            payload = resp.json()
            code = payload.get("code")
            if code in (0, "0"):
                return payload.get("data")
            if str(code) in ("10005", "10006") and attempt < attempts - 1:  # rate limited
                raise requests.ConnectionError(f"rate limited ({code})")
            raise MarketError(f"Bitunix {path} error {code}: {payload.get('msg')}")
        except (requests.Timeout, requests.ConnectionError) as e:
            if attempt == attempts - 1:
                raise
            log.warning("GET %s failed (%s) — retrying in %.0fs", path, e, delay)
            time.sleep(delay)
            delay *= 2


def _candle(d: dict) -> Candle:
    return Candle(t=int(d["time"]), o=float(d["open"]), h=float(d["high"]),
                  l=float(d["low"]), c=float(d["close"]))


def fetch_klines(session, symbol: str, end_ms: Optional[int] = None, limit: int = KLINE_MAX) -> List[Candle]:
    """Up to `limit` 4h candles before end_ms (exclusive), oldest first. May include the forming one."""
    params = {"symbol": symbol, "interval": "4h", "limit": min(limit, KLINE_MAX), "type": "LAST_PRICE"}
    if end_ms is not None:
        params["endTime"] = int(end_ms)
    data = _get(session, "/api/v1/futures/market/kline", params) or []
    rows = data if isinstance(data, list) else []
    return sorted((_candle(d) for d in rows), key=lambda c: c.t)


def fetch_history(session, symbol: str, count: Optional[int] = None, since_ms: Optional[int] = None,
                  now_ms: Optional[int] = None, grace_ms: int = 0) -> List[Candle]:
    """
    Closed 4h candles, oldest first, paging backward 200 at a time: the latest
    `count`, or everything from since_ms on. Only candles closed at least
    grace_ms before now_ms are kept.
    """
    now_ms = now_ms or int(time.time() * 1000)
    by_time = {}
    end = None
    while True:
        page = fetch_klines(session, symbol, end_ms=end)
        if not page:
            break
        for c in page:
            by_time[c.t] = c
        oldest = page[0].t
        if count is not None and len(by_time) >= count + 1:
            break
        if since_ms is not None and oldest <= since_ms:
            break
        if end is not None and oldest >= end:
            break  # no progress — never loop forever
        end = oldest
        if len(page) < 2:
            break
    candles = sorted((c for c in by_time.values() if is_closed(c.t, now_ms, grace_ms)), key=lambda c: c.t)
    if since_ms is not None:
        candles = [c for c in candles if c.t >= since_ms]
    if count is not None:
        candles = candles[-count:]
    return candles


class MarketData:
    """What the worker uses; tests swap in a fake with the same two methods."""

    def __init__(self, session: Optional[requests.Session] = None):
        self.session = session or new_session()

    def history(self, symbol: str, count: int, now_ms: int, grace_ms: int) -> List[Candle]:
        return fetch_history(self.session, symbol, count=count, now_ms=now_ms, grace_ms=grace_ms)

    def recent(self, symbol: str, limit: int) -> List[Candle]:
        return fetch_klines(self.session, symbol, limit=limit)


def gap_free(candles: List[Candle]) -> bool:
    return all(b.t - a.t == CANDLE_MS for a, b in zip(candles, candles[1:]))
