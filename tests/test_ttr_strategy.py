"""
TTR strategy maths: Pine indicators, flips, stop, sizing, and the backtest engine.
    python -m unittest discover -s tests -v
"""
import math
import unittest
from unittest import mock

from ttr import strategy as s
from ttr.config import TTRConfig
from ttr.strategy import Bar, Candle

H = s.CANDLE_MS
T0 = 1_796_169_600_000  # a 4h boundary (UTC)


def cfg(**kw) -> TTRConfig:
    return TTRConfig(**kw).validate()


def no_costs(**kw) -> TTRConfig:
    return cfg(taker_fee_pct=0.0, slippage_pct=0.0, stop_slippage_pct=0.0, **kw)


class IndicatorTests(unittest.TestCase):
    def test_alma_weights_newest_most_with_offset(self):
        # Pine: m = 0.85*(3-1) = 1.7, s = 3/6 = 0.5, weight i on the i-th oldest value.
        w = [math.exp(-((i - 1.7) ** 2) / (2 * 0.25)) for i in range(3)]
        want = (1 * w[0] + 2 * w[1] + 3 * w[2]) / sum(w)
        out = s.alma([1.0, 2.0, 3.0], 3, 0.85, 6)
        self.assertEqual(out[:2], [None, None])
        self.assertAlmostEqual(out[2], want, places=12)
        self.assertGreater(out[2], 2.0)  # leans to the newest value

    def test_alma_constant_series(self):
        out = s.alma([5.0] * 40, 34, 0.85, 6)
        self.assertIsNone(out[32])
        self.assertAlmostEqual(out[33], 5.0)

    def test_stdev_is_population(self):
        out = s.stdev([2, 4, 4, 4, 5, 5, 7, 9], 8)
        self.assertAlmostEqual(out[-1], 2.0)
        self.assertIsNone(out[-2])

    def test_atr_rma_seeded_with_sma(self):
        cs = [Candle(T0, 10, 12, 9, 11),      # TR 3 (first bar: high - low)
              Candle(T0 + H, 11, 13, 10, 12),  # TR max(3, 2, 1) = 3
              Candle(T0 + 2 * H, 12, 12.5, 6, 7),  # TR max(6.5, 0.5, 6) = 6.5
              Candle(T0 + 3 * H, 7, 15, 7, 14)]    # TR max(8, 8, 0) = 8
        self.assertEqual(s.true_range(cs), [3, 3, 6.5, 8])
        out = s.atr(cs, 3)
        self.assertEqual(out[:2], [None, None])
        self.assertAlmostEqual(out[2], (3 + 3 + 6.5) / 3)
        self.assertAlmostEqual(out[3], (1 / 3) * 8 + (2 / 3) * out[2])

    def test_lowest_highest_exclude_current(self):
        lows = [5, 3, 4, 1, 6]
        self.assertEqual(s.lowest_prev(lows, 3), [None, None, None, 3, 1])
        self.assertEqual(s.highest_prev(lows, 2), [None, None, 5, 4, 4])


class SignalTests(unittest.TestCase):
    def test_flip_risk_clamped_to_atr_band(self):
        c = cfg()
        self.assertAlmostEqual(s.flip_risk(1, 100, 2.0, 99.5, None, c), 1.5)   # 0.5 -> min 0.75*2
        self.assertAlmostEqual(s.flip_risk(1, 100, 2.0, 97, None, c), 3.0)     # inside the band
        self.assertAlmostEqual(s.flip_risk(1, 100, 2.0, 80, None, c), 6.0)     # 20 -> max 3*2
        self.assertAlmostEqual(s.flip_risk(-1, 100, 2.0, None, 103, c), 3.0)
        self.assertAlmostEqual(s.flip_risk(1, 100, 2.0, None, None, c), 1.5)   # nz(na, minRisk)
        self.assertIsNone(s.flip_risk(1, 100, None, 97, None, c))

    def _series(self):
        """Quiet market, a strong rally, then a strong sell-off."""
        cs, p = [], 100.0
        moves = [0.0] * 80 + [1.5] * 30 + [-1.5] * 40
        for i, m in enumerate(moves):
            wiggle = 0.3 if i % 2 else -0.3
            o = p
            p = p + m + wiggle
            cs.append(Candle(T0 + i * H, o, max(o, p) + 0.5, min(o, p) - 0.5, p))
        return cs

    def test_flips_once_per_trend_with_stop(self):
        c = cfg()
        cs = self._series()
        bars = s.evaluate(cs, c)
        flips = [(i, b.flip) for i, b in enumerate(bars) if b.flip]
        self.assertEqual([f for _, f in flips], [1, -1])
        self.assertTrue(80 < flips[0][0] < 110)
        self.assertTrue(110 < flips[1][0])
        for i, f in flips:
            b = bars[i]
            self.assertTrue(b.tradable)
            self.assertGreaterEqual(b.risk, 0.75 * b.atr - 1e-12)
            self.assertLessEqual(b.risk, 3.0 * b.atr + 1e-12)
            self.assertAlmostEqual(b.stop, b.close - f * b.risk)
        # Trend holds between flips.
        self.assertTrue(all(b.trend == 1 for b in bars[flips[0][0]:flips[1][0]]))

    def test_first_candles_have_no_signal(self):
        bars = s.evaluate(self._series()[:30], cfg())
        self.assertTrue(all(b.flip == 0 and b.trend == 0 for b in bars))

    def test_position_qty_includes_costs(self):
        c = cfg()   # costs per unit at 100: 100 * (2*0.05 + 0.05 + 2*0.06)/100 = 0.27
        self.assertAlmostEqual(s.cost_per_unit(100, c), 0.27)
        self.assertAlmostEqual(s.position_qty(1000, 3.0, 5.0, 100, c), 30 / 5.27)
        self.assertAlmostEqual(s.position_qty(1000, 3.0, 5.0, 100, cfg(size_for_costs=False)), 6.0)


def fake_evaluate(flips):
    """evaluate() stand-in: flips = {candle index: (direction, risk[, slope])}."""
    def run(candles, c):
        out, trend = [], 0
        for i, cd in enumerate(candles):
            f, risk, *rest = flips.get(i, (0, None))
            slope = rest[0] if rest else f * 0.5   # flips are strong (not FLAT) unless a slope is given
            if f:
                trend = f
            out.append(Bar(t=cd.t, close=cd.c, alma=None, dev=None, atr=1.0, slope=slope, trend=trend, flip=f,
                           risk=risk, stop=(cd.c - f * risk) if f else None))
        return out
    return run


def cs_from(rows):
    return [Candle(T0 + i * H, *r) for i, r in enumerate(rows)]


class BacktestTests(unittest.TestCase):
    def run_bt(self, rows, flips, c=None, capital=1000.0, risk=1.0, start=T0):
        with mock.patch.object(s, "evaluate", fake_evaluate(flips)):
            return s.backtest({"AAAUSDT": cs_from(rows)}, c or no_costs(), start_ms=start,
                              capital=capital, risk_pct=risk)

    def test_flip_reverses_at_next_open_and_stop_inside_bar(self):
        rows = [(100, 101, 99, 100),      # 0: bull flip, risk 5 -> stop 95
                (102, 104, 101, 103),     # 1: long 2 @ 102 (risk $10 of $1000)
                (103, 106, 102, 105),     # 2: bear flip, risk 4 -> stop 109
                (104, 105, 100, 101),     # 3: exit long @104 (+4); short sized from equity 1006 @104
                (108, 110, 107, 109.5),   # 4: high 110 >= 109 -> short stopped @109
                (110, 111, 100, 100)]     # 5: no flip -> stays flat
        res = self.run_bt(rows, {0: (1, 5.0), 2: (-1, 4.0)})
        self.assertEqual(len(res.trades), 2)
        long_, short = res.trades
        self.assertEqual((long_.direction, long_.entry, long_.qty, long_.exit, long_.reason), (1, 102, 2.0, 104, "Trend flip"))
        self.assertAlmostEqual(long_.pnl, 4.0)
        self.assertEqual((short.direction, short.entry, short.stop, short.exit, short.reason), (-1, 104, 109, 109, "Stop"))
        self.assertAlmostEqual(short.qty, 10.06 / 4)
        self.assertAlmostEqual(short.pnl, -10.06 / 4 * 5)
        self.assertAlmostEqual(res.equity, 1004 - 10.06 / 4 * 5)
        self.assertEqual(res.open_trades, [])

    def test_gap_through_stop_fills_at_open(self):
        rows = [(100, 101, 99, 100), (100, 101, 99, 100), (94, 95, 93, 94)]
        res = self.run_bt(rows, {0: (1, 5.0)})
        t = res.trades[0]
        self.assertEqual((t.exit, t.reason), (94, "Stop (gap)"))
        self.assertAlmostEqual(t.pnl, 2.0 * (94 - 100))

    def test_stop_on_entry_bar(self):
        rows = [(100, 101, 99, 100), (100, 101, 94, 96)]
        res = self.run_bt(rows, {0: (1, 5.0)})
        self.assertEqual((res.trades[0].exit, res.trades[0].reason), (95, "Stop"))

    def test_no_entries_before_start(self):
        rows = [(100, 101, 99, 100)] * 4
        res = self.run_bt(rows, {0: (1, 5.0)}, start=T0 + H)
        self.assertEqual(res.trades + res.open_trades, [])

    def test_costs_and_slippage(self):
        c = cfg()  # taker 0.06%, slippage 0.05%, stop slippage +0.05%
        rows = [(100, 101, 99, 100), (100, 101, 99.5, 100), (100, 100, 90, 92)]
        res = self.run_bt(rows, {0: (1, 5.0)}, c=c)
        t = res.trades[0]
        entry = 100 * 1.0005
        qty = 10 / (5 + entry * 0.27 / 100)
        exit_ = 95 * (1 - 0.001)
        self.assertAlmostEqual(t.entry, entry)
        self.assertAlmostEqual(t.qty, qty)
        self.assertAlmostEqual(t.exit, exit_)
        want = -qty * entry * 0.0006 + qty * (exit_ - entry) - qty * exit_ * 0.0006
        self.assertAlmostEqual(t.pnl, want)
        # Sized for costs: a full stop-out loses about the 1% risk, not more.
        self.assertAlmostEqual(t.pnl, -10.0, delta=0.05)

    def test_flat_flip_closes_but_does_not_enter(self):
        rows = [(100, 101, 99, 100), (102, 104, 101, 103), (103, 106, 102, 105), (104, 105, 100, 101)]
        res = self.run_bt(rows, {0: (1, 5.0), 2: (-1, 4.0, -0.1)}, c=no_costs(flat_slope=0.2))
        self.assertEqual(len(res.trades), 1)
        self.assertEqual((res.trades[0].direction, res.trades[0].reason), (1, "Trend flip"))
        self.assertEqual(res.open_trades, [])
        res = self.run_bt(rows, {0: (1, 5.0), 2: (-1, 4.0, -0.1)}, c=no_costs(flat_slope=0))
        self.assertEqual(len(res.open_trades), 1)

    def test_is_flat(self):
        c = cfg(flat_slope=0.2)
        bar = lambda slope: Bar(t=0, close=1, alma=1, dev=1, atr=1, slope=slope, trend=1, flip=1, risk=1, stop=0)
        self.assertTrue(s.is_flat(bar(0.19), c))
        self.assertTrue(s.is_flat(bar(-0.19), c))
        self.assertTrue(s.is_flat(bar(None), c))
        self.assertFalse(s.is_flat(bar(0.2), c))
        self.assertFalse(s.is_flat(bar(-0.5), c))
        self.assertFalse(s.is_flat(bar(0.1), cfg()))   # off by default
        with self.assertRaises(RuntimeError):
            cfg(flat_slope=0.05)   # below TTR_SLOPE_MIN

    def test_short_entry_and_stats(self):
        rows = [(100, 101, 99, 100), (100, 100.5, 95, 96), (96, 97, 90, 91)]
        res = self.run_bt(rows, {0: (-1, 4.0)})
        self.assertEqual(len(res.open_trades), 1)
        o = res.open_trades[0]
        self.assertEqual((o.direction, o.entry, o.stop), (-1, 100, 104))
        self.assertAlmostEqual(res.equity, 1000 + 2.5 * (100 - 91))


if __name__ == "__main__":
    unittest.main()
