"""
TTR worker flow with a fake market and a fake Bitunix — no network, no keys.
    python -m unittest discover -s tests -v
"""
import math
import os
import tempfile
import types
import unittest
from unittest import mock

from ttr import strategy as s
from ttr import worker as w
from ttr.config import TTRConfig
from ttr.store import Store, live_owned_symbols
from ttr.strategy import Bar, Candle

H = s.CANDLE_MS
T0 = 1_796_169_600_000
SYM = "ZECUSDT"


class FakeMarket:
    def __init__(self, n=60):
        self.candles = [Candle(T0 + i * H, 100, 101, 99, 100) for i in range(n)]

    def add(self, close=100.0):
        t = self.candles[-1].t + H
        self.candles.append(Candle(t, close, close + 1, close - 1, close))
        return t

    def history(self, symbol, count, now_ms, grace_ms):
        return [c for c in self.candles if s.is_closed(c.t, now_ms, grace_ms)][-count:]

    def recent(self, symbol, limit):
        return self.candles[-limit:]


class FakeExchange:
    def __init__(self):
        self.positions = {}
        self.history = {}
        self.equity = 1000.0
        self.available = 1000.0
        self.price = 100.0
        self.min_qty = 0.001
        self.foreign = []
        self.close_fails = False
        self.sl_fails = False
        self.attach_sl = True
        self.calls = []
        self._n = 0

    def clock_drift_seconds(self): return 0.0
    def position_mode(self): return "ONE_WAY"
    def account(self):
        return {"equity": self.equity, "wallet": self.equity, "available": self.available, "unrealized_pnl": 0.0}
    def instrument(self, sym):
        return {"status": "OPEN", "api": True, "min_qty": self.min_qty, "qty_decimals": 3,
                "price_decimals": 4, "max_leverage": 50}
    def round_qty(self, sym, q): return max(math.floor(q * 1000 + 1e-9) / 1000, self.min_qty)
    def round_price(self, sym, p): return round(p, 4)
    def fmt_price(self, sym, p): return f"{p:g}"
    def max_leverage(self, sym): return 50
    def last_price(self, sym): return self.price
    def raw_positions(self):
        return [{"symbol": k, "positionId": p["position_id"]} for k, p in self.positions.items()]
    def position(self, sym): return self.positions.get(sym)
    def find_order(self, sym, cid): return {"order_id": "o1", "status": "FILLED"}
    def foreign_activity(self, sym): return list(self.foreign)
    def prepare_symbol(self, sym, lev, margin): self.calls.append(("prepare", sym, lev, margin))

    def place_entry(self, sym, side, qty, stop, cid):
        self.calls.append(("entry", sym, side, qty, stop, cid))
        self._n += 1
        sl = stop if self.attach_sl else 0.0
        self.positions[sym] = {"symbol": sym, "position_id": f"p{self._n}", "side": "LONG" if side == "BUY" else "SHORT",
                               "size": qty, "avg_price": self.price, "stop_loss": sl, "sl_prices": [sl] if sl else []}
        return f"o{self._n}"

    def ensure_sl(self, sym, stop):
        self.calls.append(("sl", sym, stop))
        if self.sl_fails:
            raise RuntimeError("SL rejected")
        p = self.positions[sym]
        p["stop_loss"], p["sl_prices"] = stop, [stop]

    def close_position(self, sym):
        self.calls.append(("close", sym))
        if self.close_fails:
            raise RuntimeError("close rejected")
        p = self.positions.pop(sym, None)
        if not p:
            return 0.0
        self.fill_history(p, self.price)
        return p["size"]

    def fill_history(self, p, price):
        d = 1 if p["side"] == "LONG" else -1
        self.history[p["position_id"]] = {
            "close_price": price, "entry_price": p["avg_price"], "fee": 0.1, "funding": 0.0,
            "realized_pnl": (price - p["avg_price"]) * p["size"] * d, "qty": p["size"], "close_time": 0, "raw": {}}

    def cancel_position_tpsl(self, sym, pid): return 0
    def history_position(self, sym, pid): return self.history.get(pid)


def fake_evaluate(flips):
    """flips: {candle open time: (direction, risk[, slope])} — the trend follows the flips."""
    def run(candles, c):
        out, trend = [], 0
        for cd in candles:
            f, risk, *rest = flips.get(cd.t, (0, None))
            slope = rest[0] if rest else f * 0.5   # flips are strong (not FLAT) unless a slope is given
            if f:
                trend = f
            out.append(Bar(t=cd.t, close=cd.c, alma=None, dev=None, atr=1.0, slope=slope, trend=trend, flip=f,
                           risk=risk, stop=(cd.c - f * risk) if f else None))
        return out
    return run


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "ttr.db")
        self.store = Store(self.db_path)
        self.market = FakeMarket()
        self.ex = FakeExchange()
        self.sent = []
        self.flips = {}
        self.now = (self.market.candles[-1].t + H) / 1000 + 60
        self.bot_cfg = types.SimpleNamespace(MAX_RISK_PERCENT=5.0, DEFAULT_MARGIN_MODE="CROSS",
                                             leverage_for_price=lambda p: 20, LEVERAGE_TIERS_RAW="0:20")
        self.cfg = TTRConfig(enabled=True, symbols=[SYM]).validate()
        patches = [mock.patch.object(s, "evaluate", fake_evaluate(self.flips)),
                   mock.patch.object(w, "setup_logging", lambda: None),
                   mock.patch.object(w, "RECONCILE_SECONDS", 10 ** 9)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.worker = w.TTRWorker(self.cfg, self.store, self.sent.append, self.ex, self.market, self.bot_cfg,
                                  clock=lambda: self.now, sleep=lambda x: None)
        self.worker.startup()
        self.sent.clear()

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def new_candle(self, flip=0, risk=5.0, close=100.0, late_min=1, slope=None):
        t = self.market.add(close)
        if flip:
            self.flips[t] = (flip, risk) if slope is None else (flip, risk, slope)
        self.now = (t + H) / 1000 + late_min * 60
        self.worker._last_position_check = 0
        self.worker.tick()
        return t

    def entries(self):
        return [c for c in self.ex.calls if c[0] == "entry"]

    def text(self):
        return "\n".join(self.sent)

    # ---------- tests ----------

    def test_first_run_waits_for_next_flip(self):
        # A flip on a candle the worker hadn't seen at startup is never traded.
        store2 = Store(os.path.join(self.tmp.name, "fresh.db"))
        self.flips[self.market.candles[-1].t] = (1, 5.0)
        w2 = w.TTRWorker(self.cfg, store2, self.sent.append, self.ex, self.market, self.bot_cfg,
                         clock=lambda: self.now, sleep=lambda x: None)
        w2.startup()
        w2.tick()
        self.assertEqual(self.entries(), [])
        self.assertEqual(store2.get(f"last_candle:{SYM}"), self.market.candles[-1].t)
        store2.close()

    def test_bull_flip_enters_long_with_stop_and_cost_sizing(self):
        t = self.new_candle(flip=1, risk=5.0)
        self.assertEqual(len(self.entries()), 1)
        _, sym, side, qty, stop, cid = self.entries()[0]
        self.assertEqual((sym, side, stop, cid), (SYM, "BUY", 95.0, f"ttr{SYM}{t // 1000}"))
        self.assertAlmostEqual(qty, math.floor(30 / 5.27 * 1000) / 1000)  # 3% of 1000, costs 0.27/unit
        self.assertIn(("prepare", SYM, 20, "CROSS"), self.ex.calls)
        tr = self.store.active_trade(SYM)
        self.assertEqual((tr["status"], tr["direction"], tr["protected"], tr["position_id"]), ("open", 1, 1, "p1"))
        self.assertAlmostEqual(tr["risk_amount"], 30.0)

    def test_opposite_flip_closes_then_reverses(self):
        self.new_candle(flip=1, risk=5.0)
        self.ex.price = 103.0
        self.new_candle(flip=-1, risk=4.0, close=103.0)
        self.assertEqual([c[0] for c in self.ex.calls if c[0] in ("entry", "close")], ["entry", "close", "entry"])
        self.assertEqual(self.entries()[1][2], "SELL")
        self.assertEqual(self.entries()[1][4], 107.0)
        closed = self.store.closed_trades()
        self.assertEqual(len(closed), 1)
        self.assertEqual(closed[0]["exit_reason"], "Trend flip")
        self.assertAlmostEqual(closed[0]["pnl"], 3.0 * closed[0]["qty"] - 0.1)
        self.assertEqual(self.store.active_trade(SYM)["direction"], -1)

    def test_close_failure_blocks_entry_and_retries(self):
        self.new_candle(flip=1, risk=5.0)
        self.ex.close_fails = True
        t = self.new_candle(flip=-1, risk=4.0)
        self.assertEqual(len(self.entries()), 1)
        self.assertEqual(self.store.active_trade(SYM)["status"], "closing")
        self.assertLess(self.store.get(f"last_candle:{SYM}"), t)   # not marked done
        self.ex.close_fails = False
        self.worker.tick()
        self.assertEqual(len(self.entries()), 2)
        self.assertEqual(self.entries()[1][2], "SELL")
        self.assertEqual(self.text().count("trend flipped to BEAR"), 1)   # announced once

    def test_late_entry_skipped_but_exit_done(self):
        self.new_candle(flip=1, risk=5.0)
        self.new_candle(flip=-1, risk=4.0, late_min=40)
        self.assertEqual(len(self.entries()), 1)
        self.assertEqual(self.store.active_trade(SYM), None)
        self.assertIn("too late", self.text())

    def test_missed_flip_while_offline_closes_position(self):
        self.new_candle(flip=1, risk=5.0)
        t1 = self.market.add()
        self.flips[t1] = (-1, 4.0)       # flip happened while offline
        self.market.add()                # newest candle: no flip
        self.now = (self.market.candles[-1].t + H) / 1000 + 60
        self.worker.tick()
        self.assertIn(("close", SYM), self.ex.calls)
        self.assertEqual(len(self.entries()), 1)
        self.assertIsNone(self.store.active_trade(SYM))

    def test_foreign_position_skips_entry(self):
        self.ex.foreign = ["open BUY position of 1"]
        self.new_candle(flip=1)
        self.assertEqual(self.entries(), [])
        self.assertIn("not created by TTR", self.text())

    def test_min_qty_above_max_risk_skips(self):
        self.ex.min_qty = 10.0   # 10 units x (5 + 0.27) = $52.7 = 5.27% > 5%
        self.new_candle(flip=1, risk=5.0)
        self.assertEqual(self.entries(), [])
        self.assertIn("MAX_RISK_PERCENT", self.text())

    def test_not_enough_margin_skips(self):
        self.ex.available = 1.0
        self.new_candle(flip=1)
        self.assertEqual(self.entries(), [])
        self.assertIn("not enough available margin", self.text())

    def test_price_past_stop_skips(self):
        self.ex.price = 94.0
        self.new_candle(flip=1, risk=5.0)
        self.assertEqual(self.entries(), [])
        self.assertIn("already past the stop", self.text())

    def test_short_disabled(self):
        self.worker.cfg.allow_short = False
        self.new_candle(flip=-1)
        self.assertEqual(self.entries(), [])

    def test_flat_flip_skips_entry(self):
        self.worker.cfg.flat_slope = 0.2
        self.new_candle(flip=1, slope=0.15)          # |slope| 0.15 < TTR_FLAT_SLOPE 0.20
        self.assertEqual(self.entries(), [])
        self.assertIn("FLAT ribbon", self.text())

    def test_flat_flip_still_closes_open_trade(self):
        self.worker.cfg.flat_slope = 0.2
        self.new_candle(flip=1)
        self.assertEqual(len(self.entries()), 1)
        self.new_candle(flip=-1, slope=-0.1)
        self.assertIn(("close", SYM), self.ex.calls)
        self.assertEqual(len(self.entries()), 1)    # no short opened
        self.assertIsNone(self.store.active_trade(SYM))

    def test_flat_filter_off_by_default(self):
        self.assertEqual(self.worker.cfg.flat_slope, 0)
        self.new_candle(flip=1, slope=0.09)
        self.assertEqual(len(self.entries()), 1)

    def test_paused_skips_entry_but_flip_still_closes(self):
        self.new_candle(flip=1)
        self.worker.set_paused(True)
        self.new_candle(flip=-1)
        self.assertIn(("close", SYM), self.ex.calls)
        self.assertEqual(len(self.entries()), 1)
        self.assertIn("paused", self.text())

    def test_stop_out_recorded_and_no_reentry_until_next_flip(self):
        self.new_candle(flip=1, risk=5.0)
        p = self.ex.positions.pop(SYM)
        self.ex.fill_history(p, 95.0)
        self.new_candle()
        closed = self.store.closed_trades()
        self.assertEqual(closed[0]["exit_reason"], "Stop loss")
        self.assertAlmostEqual(closed[0]["pnl"], -5.0 * closed[0]["qty"] - 0.1)
        self.assertAlmostEqual(closed[0]["r_mult"], closed[0]["pnl"] / 30.0)
        self.new_candle()
        self.assertEqual(len(self.entries()), 1)

    def test_missing_sl_after_fill_is_placed(self):
        self.ex.attach_sl = False
        self.new_candle(flip=1, risk=5.0)
        self.assertIn(("sl", SYM, 95.0), self.ex.calls)
        self.assertEqual(self.store.active_trade(SYM)["protected"], 1)

    def test_sl_impossible_closes_position(self):
        self.ex.attach_sl = False
        self.ex.sl_fails = True
        self.new_candle(flip=1, risk=5.0)
        self.assertIn(("close", SYM), self.ex.calls)
        self.assertIn("Position CLOSED", self.text())
        self.worker.check_positions(force=True)
        self.assertEqual(self.store.closed_trades()[0]["exit_reason"], "Unprotected")

    def test_reconcile_resets_moved_sl(self):
        self.new_candle(flip=1, risk=5.0)
        self.ex.positions[SYM]["sl_prices"] = [90.0]
        self.worker.reconcile()
        self.assertEqual(self.ex.calls[-1], ("sl", SYM, 95.0))
        self.assertIn("resetting", self.text())

    def test_manual_close(self):
        self.new_candle(flip=1)
        out = self.worker.close_trades("ZEC")
        self.assertIn("closed at market", out)
        self.assertEqual(self.store.closed_trades()[0]["exit_reason"], "Manual close")
        self.assertIn("ZECUSDT", self.worker.status_text())

    def test_entry_idempotent_per_candle(self):
        t = self.new_candle(flip=1)
        self.store.set(f"last_candle:{SYM}", t - H)   # as if the tick died before marking it
        self.worker.tick()
        self.assertEqual(len(self.entries()), 1)

    def test_owned_symbols_for_main_reconcile(self):
        self.assertEqual(live_owned_symbols(self.db_path), [])
        self.new_candle(flip=1)
        self.assertEqual(live_owned_symbols(self.db_path), [SYM])
        self.worker.close_trades("all")
        self.assertEqual(live_owned_symbols(self.db_path), [])
        self.assertEqual(live_owned_symbols(os.path.join(self.tmp.name, "missing.db")), [])


if __name__ == "__main__":
    unittest.main()
