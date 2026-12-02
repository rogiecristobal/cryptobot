"""
The TTR worker's private Bitunix calls.

It uses its OWN BitunixClient instance (own HTTP session), so nothing it does
changes the existing bot's client. Signing, endpoints, rounding and TP/SL
handling are the existing client's (live-tested). Entries carry a fixed client
order ID per signal ("ttr" + symbol + candle time), so a retried request can
never open a second position.

Endpoints used:
  GET  /api/v1/futures/account                         equity / available (existing client)
  GET  /api/v1/futures/market/tickers                  last price (existing client)
  GET  /api/v1/futures/market/trading_pairs            precision, min qty, max leverage (existing client)
  GET  /api/v1/futures/position/get_pending_positions  (existing client)
  GET  /api/v1/futures/trade/get_pending_orders        (existing client)
  GET  /api/v1/futures/trade/get_order_detail          lookup by clientId (existing client)
  GET  /api/v1/futures/tpsl/get_pending_orders         (existing client)
  POST /api/v1/futures/trade/place_order               market order with slPrice attached (existing client)
  POST /api/v1/futures/tpsl/position/place_order|modify_order   SL (existing set_position_sl)
  POST /api/v1/futures/tpsl/cancel_order               (existing client)
  POST /api/v1/futures/trade/flash_close_position      (existing client)
  POST /api/v1/futures/account/change_margin_mode|change_leverage (existing client)
  GET  /api/v1/futures/position/get_history_positions  closed position: close price, fee, funding, PnL
"""
import logging
import threading
import time
from typing import Optional

from bitunix_client import BitunixClient, _as_list, _f

log = logging.getLogger("ttr.exchange")

MIN_REQUEST_GAP = 0.15  # seconds between this worker's requests (well under Bitunix's limits)


class TTRExchange:
    def __init__(self, client: Optional[BitunixClient] = None):
        self.client = client or BitunixClient()
        self._throttle_lock = threading.Lock()
        self._last_request = 0.0

    def _throttle(self):
        with self._throttle_lock:
            wait = self._last_request + MIN_REQUEST_GAP - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last_request = time.monotonic()

    # ---------- diagnostics ----------

    def clock_drift_seconds(self) -> Optional[float]:
        self._throttle()
        return self.client.clock_drift_seconds()

    def position_mode(self) -> str:
        self._throttle()
        return self.client.get_position_mode()

    # ---------- account ----------

    def account(self) -> dict:
        """{'equity': wallet + unrealized PnL, 'wallet', 'available', 'unrealized_pnl'}."""
        self._throttle()
        w = self.client.get_wallet_info()
        return {"equity": w["equity"] + w["unrealized_pnl"], "wallet": w["equity"],
                "available": w["available"], "unrealized_pnl": w["unrealized_pnl"]}

    # ---------- instrument ----------

    def instrument(self, symbol: str) -> dict:
        self._throttle()
        info = self.client.get_instrument_info(symbol)
        return {
            "status": str(info.get("symbolStatus") or "OPEN").upper(),
            "api": info.get("isApiSupported") is not False,
            "min_qty": _f(info.get("minTradeVolume")),
            "qty_decimals": int(info.get("basePrecision") or 0),
            "price_decimals": int(info.get("quotePrecision") or 0),
            "max_leverage": int(_f(info.get("maxLeverage"))),
        }

    def check_tradable(self, symbol: str):
        self._throttle()
        self.client.check_tradable(symbol)

    def round_qty(self, symbol: str, qty: float) -> float:
        self._throttle()
        return self.client.round_qty(symbol, qty)

    def round_price(self, symbol: str, price: float) -> float:
        self._throttle()
        return self.client.round_price(symbol, price)

    def fmt_price(self, symbol: str, price: float) -> str:
        try:
            return self.client.format_price(symbol, float(price))
        except Exception:
            return f"{price:g}"

    def max_leverage(self, symbol: str) -> int:
        self._throttle()
        return self.client.get_max_leverage(symbol)

    def last_price(self, symbol: str) -> float:
        self._throttle()
        return self.client.get_last_price(symbol)

    # ---------- positions / orders ----------

    def raw_positions(self) -> list:
        """Every open position on the account, raw Bitunix rows (one request)."""
        self._throttle()
        return self.client._raw_positions()

    def position(self, symbol: str) -> Optional[dict]:
        """Normalized position (see bitunix_client) incl. stop_loss coverage and sl_prices."""
        self._throttle()
        return self.client.get_open_position(symbol)

    def find_order(self, symbol: str, client_id: str) -> Optional[dict]:
        self._throttle()
        return self.client.find_order(symbol, client_id)

    def foreign_activity(self, symbol: str) -> list:
        """
        Anything on the symbol the worker didn't create. The worker only calls
        this when it holds nothing there, so any open position is foreign, and
        so is any open order (its own entries are market orders that never rest).
        """
        found = []
        self._throttle()
        for p in self.client._raw_positions(symbol):
            if p.get("symbol") == symbol:
                found.append(f"open {p.get('side')} position of {p.get('qty')}")
        self._throttle()
        for o in self.client.get_open_orders(symbol):
            found.append(f"open {o['side']} {o['order_type']} order {o['order_id']}")
        return found

    # ---------- entry / protection / close ----------

    def prepare_symbol(self, symbol: str, leverage: int, margin_mode: str):
        """Margin mode and leverage, exactly as /place sets them before its entry."""
        self._throttle()
        self.client.set_margin_mode(symbol, margin_mode)
        self._throttle()
        self.client.set_leverage(symbol, leverage)

    def place_entry(self, symbol: str, side: str, qty: float, stop: float, client_id: str) -> str:
        """Market order with the SL attached, under a fixed clientId (retries can't duplicate it)."""
        self._throttle()
        return self.client.place_market_order(symbol, side, qty, stop_loss=stop, client_id=client_id)

    def ensure_sl(self, symbol: str, stop: float):
        """Every SL on the position at `stop`, covering the whole position. Raises on failure."""
        self._throttle()
        self.client.set_position_sl(symbol, stop)

    def close_position(self, symbol: str) -> float:
        """Flash-close the symbol's position. Returns the qty closed (0 if none)."""
        self._throttle()
        return self.client.close_position_market(symbol)

    def cancel_position_tpsl(self, symbol: str, position_id: str) -> int:
        """Cancel TP/SL orders still pending for a (worker-owned, closed) position."""
        if not position_id:
            return 0
        self._throttle()
        orders = self.client.get_tpsl_orders(symbol, position_id)
        for o in orders:
            self._throttle()
            self.client.cancel_tpsl(symbol, o.get("id") or o.get("orderId"))
        return len(orders)

    # ---------- history ----------

    def history_position(self, symbol: str, position_id: str) -> Optional[dict]:
        """
        A closed position from Get history positions, or None if not listed yet:
        {'close_price', 'entry_price', 'fee', 'funding', 'realized_pnl', 'qty', 'close_time', 'raw'}.
        Per the Bitunix docs realizedPNL excludes fees and funding.
        """
        if not position_id:
            return None
        self._throttle()
        data = self.client._get("/api/v1/futures/position/get_history_positions",
                                symbol=symbol, positionId=position_id, limit=10)
        rows = [p for p in _as_list(data, "positionList") if str(p.get("positionId")) == str(position_id)]
        if not rows:
            return None
        p = rows[0]
        return {
            "close_price": _f(p.get("closePrice")),
            "entry_price": _f(p.get("entryPrice")),
            "fee": _f(p.get("fee")),
            "funding": _f(p.get("funding")),
            "realized_pnl": _f(p.get("realizedPNL")),
            "qty": _f(p.get("maxQty")),
            "close_time": int(_f(p.get("mtime"))) or int(time.time() * 1000),
            "raw": {k: p.get(k) for k in ("closePrice", "entryPrice", "fee", "funding", "realizedPNL",
                                          "maxQty", "mtime", "side")},
        }
