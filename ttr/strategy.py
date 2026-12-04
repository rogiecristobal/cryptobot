"""
TTR strategy maths. Pure functions, no network, no bot config.

Everything mirrors the Pine script's f_engine() with its default settings
(Exit Mode "Trend Flip Only", Stop Management "Fixed"):

  alma  = ta.alma(close, 34, 0.85, 6)
  dev   = ta.stdev(close, 34)                (population stdev, Pine's default)
  atr   = ta.atr(14)                         (RMA of true range)
  slope = (alma - alma[3]) / atr             (0 when atr is not > 0)
  bull setup: slope >  0.08 and close > alma + 0.65 * dev
  bear setup: slope < -0.08 and close < alma - 0.65 * dev
  trend flips to 1 on a bull setup when trend != 1, else to -1 on a bear
  setup when trend != -1.
  On a flip: exit any trade at the next open; enter the new direction at the
  next open with stop = signal close -/+ risk, where
  risk = clamp(close - lowest(low, 12)[1]  (long) | highest(high, 12)[1] - close (short),
               0.75 * atr, 3 * atr)
  The stop never moves. Stopped out -> flat until the next flip.

Bot-only filter (not in the Pine script): a flip whose |slope| is below
flat_slope is a FLAT ribbon. Its entry is skipped; it still flips the trend
and still closes an open trade.

Values that are `na` in Pine are None here.
"""
import math
from dataclasses import dataclass, field
from typing import Dict, List, Optional

CANDLE_MS = 4 * 60 * 60 * 1000


@dataclass(frozen=True)
class Candle:
    t: int      # open time, ms UTC
    o: float
    h: float
    l: float
    c: float


def last_closed_open_time(now_ms: int, grace_ms: int = 0) -> int:
    """Open time of the newest 4h candle that closed at least grace_ms ago."""
    return ((now_ms - grace_ms) // CANDLE_MS) * CANDLE_MS - CANDLE_MS


def is_closed(t: int, now_ms: int, grace_ms: int = 0) -> bool:
    return t + CANDLE_MS + grace_ms <= now_ms


# ---------- Pine indicators ----------

def alma(src: List[float], length: int, offset: float, sigma: float) -> List[Optional[float]]:
    """ta.alma (floor=false): weight i applies to the i-th oldest value of the window."""
    m = offset * (length - 1)
    s = length / sigma
    weights = [math.exp(-((i - m) ** 2) / (2 * s * s)) for i in range(length)]
    norm = sum(weights)
    out: List[Optional[float]] = [None] * len(src)
    for j in range(length - 1, len(src)):
        total = 0.0
        for w, x in zip(weights, src[j - length + 1:j + 1]):
            total += x * w
        out[j] = total / norm
    return out


def stdev(src: List[float], length: int) -> List[Optional[float]]:
    """ta.stdev(biased=true): population standard deviation; deviations within 1e-10 count as 0."""
    out: List[Optional[float]] = [None] * len(src)
    for j in range(length - 1, len(src)):
        window = src[j - length + 1:j + 1]
        avg = sum(window) / length
        ss = 0.0
        for x in reversed(window):
            d = x - avg
            if abs(d) <= 1e-10:
                d = 0.0
            ss += d * d
        out[j] = math.sqrt(ss / length)
    return out


def true_range(candles: List[Candle]) -> List[float]:
    out = []
    for i, c in enumerate(candles):
        if i == 0:
            out.append(c.h - c.l)
        else:
            pc = candles[i - 1].c
            out.append(max(c.h - c.l, abs(c.h - pc), abs(c.l - pc)))
    return out


def rma(src: List[float], length: int) -> List[Optional[float]]:
    """ta.rma: seeded with the SMA of the first `length` values, then alpha = 1/length."""
    out: List[Optional[float]] = [None] * len(src)
    if len(src) < length:
        return out
    alpha = 1.0 / length
    prev = sum(src[:length]) / length
    out[length - 1] = prev
    for i in range(length, len(src)):
        prev = alpha * src[i] + (1 - alpha) * prev
        out[i] = prev
    return out


def atr(candles: List[Candle], length: int) -> List[Optional[float]]:
    return rma(true_range(candles), length)


def lowest_prev(src: List[float], n: int) -> List[Optional[float]]:
    """ta.lowest(src, n)[1]: lowest of the n values before the current one."""
    return [min(src[i - n:i]) if i >= n else None for i in range(len(src))]


def highest_prev(src: List[float], n: int) -> List[Optional[float]]:
    return [max(src[i - n:i]) if i >= n else None for i in range(len(src))]


# ---------- signals ----------

@dataclass
class Bar:
    t: int
    close: float
    alma: Optional[float]
    dev: Optional[float]
    atr: Optional[float]
    slope: Optional[float]
    trend: int                  # trend after this candle: 1, -1 or 0 (not set yet)
    flip: int = 0               # 1 bull flip, -1 bear flip, 0 none
    risk: Optional[float] = None    # stop distance for a trade in the flip direction
    stop: Optional[float] = None    # close - flip * risk

    @property
    def tradable(self) -> bool:
        return self.flip != 0 and self.risk is not None and self.risk > 0


def is_flat(bar: Bar, cfg) -> bool:
    """FLAT ribbon: |ALMA slope| below cfg.flat_slope (0 turns the filter off). No entries on a FLAT flip."""
    if cfg.flat_slope <= 0:
        return False
    return bar.slope is None or abs(bar.slope) < cfg.flat_slope


def flip_risk(flip: int, close: float, atr_v: Optional[float], swing_low: Optional[float],
              swing_high: Optional[float], cfg) -> Optional[float]:
    """Stop distance for a trade in the flip direction, clamped to [min, max] x ATR (Pine nz/max/min)."""
    if atr_v is None:
        return None
    min_risk = atr_v * cfg.min_stop_atr
    max_risk = atr_v * cfg.max_stop_atr
    swing = swing_low if flip == 1 else swing_high
    if swing is None:
        raw = min_risk
    else:
        raw = close - swing if flip == 1 else swing - close
    return min(max(raw, min_risk), max_risk)


def evaluate(candles: List[Candle], cfg) -> List[Bar]:
    """One Bar per candle. The trend starts at 0 on the first candle given."""
    closes = [c.c for c in candles]
    alma_v = alma(closes, cfg.alma_length, cfg.alma_offset, cfg.alma_sigma)
    dev_v = stdev(closes, cfg.dev_length)
    atr_v = atr(candles, cfg.atr_length)
    lows = lowest_prev([c.l for c in candles], cfg.stop_lookback)
    highs = highest_prev([c.h for c in candles], cfg.stop_lookback)
    k = cfg.slope_length

    bars: List[Bar] = []
    trend = 0
    for i, c in enumerate(candles):
        a, d, r = alma_v[i], dev_v[i], atr_v[i]
        if r is not None and r > 0:
            a_prev = alma_v[i - k] if i >= k else None
            slope = (a - a_prev) / r if a is not None and a_prev is not None else None
        else:
            slope = 0.0
        bull = (slope is not None and slope > cfg.slope_min and a is not None and d is not None
                and c.c > a + d * cfg.dev_mult)
        bear = (slope is not None and slope < -cfg.slope_min and a is not None and d is not None
                and c.c < a - d * cfg.dev_mult)
        flip = 0
        if trend != 1 and bull:
            trend, flip = 1, 1
        elif trend != -1 and bear:
            trend, flip = -1, -1
        bar = Bar(t=c.t, close=c.c, alma=a, dev=d, atr=r, slope=slope, trend=trend, flip=flip)
        if flip:
            bar.risk = flip_risk(flip, c.c, r, lows[i], highs[i], cfg)
            if bar.risk is not None:
                bar.stop = c.c - flip * bar.risk
        bars.append(bar)
    return bars


# ---------- sizing ----------

def cost_per_unit(entry_price: float, cfg) -> float:
    """Expected cost per unit of a full stop-out: entry + stop slippage and both taker fees (Pine costUnit)."""
    return entry_price * (2 * cfg.slippage_pct + cfg.stop_slippage_pct + 2 * cfg.taker_fee_pct) / 100.0


def position_qty(equity: float, risk_pct: float, risk: float, entry_price: float, cfg) -> float:
    """Pine: qty = riskAmt / (risk + costUnit) — risk is the distance from the SIGNAL close to the stop."""
    risk_amt = equity * risk_pct / 100.0
    cost = cost_per_unit(entry_price, cfg) if cfg.size_for_costs else 0.0
    return risk_amt / (risk + cost)


# ---------- Pine-exact portfolio backtest ----------

@dataclass
class SimTrade:
    symbol: str
    direction: int
    signal_time: int
    entry_time: int
    entry: float
    stop: float
    risk: float
    qty: float
    risk_amt: float
    pnl: float = 0.0            # net of both fees
    exit_time: Optional[int] = None
    exit: Optional[float] = None
    reason: str = ""

    @property
    def r(self) -> float:
        return self.pnl / self.risk_amt if self.risk_amt > 0 else 0.0


@dataclass
class _CoinState:
    pend_dir: int = 0
    pend_ref: float = 0.0
    pend_risk: float = 0.0
    pend_time: int = 0
    pend_exit: bool = False
    trade: Optional[SimTrade] = None
    mark: Optional[float] = None


@dataclass
class BacktestResult:
    capital: float
    equity: float
    trades: List[SimTrade]
    open_trades: List[SimTrade]
    max_dd_pct: float
    max_leverage: float
    max_open: int
    trends: Dict[str, int] = field(default_factory=dict)

    @property
    def net_pct(self) -> float:
        return (self.equity / self.capital - 1) * 100

    @staticmethod
    def stats(trades: List[SimTrade]) -> dict:
        wins = [t for t in trades if t.pnl > 0]
        gross_win = sum(t.pnl for t in wins)
        gross_loss = -sum(t.pnl for t in trades if t.pnl <= 0)
        return {
            "trades": len(trades),
            "wins": len(wins),
            "win_rate": len(wins) / len(trades) * 100 if trades else None,
            "net": sum(t.pnl for t in trades),
            "profit_factor": gross_win / gross_loss if gross_loss > 0 else (math.inf if trades else None),
            "avg_r": sum(t.r for t in trades) / len(trades) if trades else None,
        }


def backtest(data: Dict[str, List[Candle]], cfg, start_ms: int, end_ms: Optional[int] = None,
             capital: float = 300.0, risk_pct: Optional[float] = None) -> BacktestResult:
    """
    The Pine portfolio: one shared compounding account; each entry is sized
    from the equity (cash + open P&L) at the previous bar's close. Entries and
    flip exits fill at the next bar's open with slippage; a stop fills inside
    the bar at the stop with stop slippage, or at the open if the open is
    already through it. Only Trend Flip Only + Fixed stop (the defaults).
    A FLAT flip (is_flat) closes the open trade but opens no new one.
    """
    risk_pct = cfg.risk_pct if risk_pct is None else risk_pct
    end_ms = end_ms if end_ms is not None else 2 ** 62
    slip = cfg.slippage_pct / 100.0
    s_slip = (cfg.slippage_pct + cfg.stop_slippage_pct) / 100.0
    taker = cfg.taker_fee_pct / 100.0

    symbols = list(data)
    bars = {s: evaluate(data[s], cfg) for s in symbols}
    index = {s: {c.t: i for i, c in enumerate(data[s])} for s in symbols}
    times = sorted({c.t for s in symbols for c in data[s]})
    state = {s: _CoinState() for s in symbols}

    cash = capital
    equity_prev = capital
    peak = capital
    max_dd = max_lev = 0.0
    max_open = 0
    closed: List[SimTrade] = []

    def close_trade(st: _CoinState, t: int, px: float, reason: str):
        nonlocal cash
        tr = st.trade
        pnl = tr.qty * (px - tr.entry) * tr.direction - tr.qty * px * taker
        cash += pnl
        tr.pnl += pnl
        tr.exit, tr.exit_time, tr.reason = px, t, reason
        closed.append(tr)
        st.trade = None

    for t in times:
        for s in symbols:
            i = index[s].get(t)
            if i is None:
                continue
            c, bar, st = data[s][i], bars[s][i], state[s]
            st.mark = c.c

            # 1. Trend-flip exit at the open
            if st.pend_exit and st.trade:
                close_trade(st, t, c.o * (1 - st.trade.direction * slip), "Trend flip")
            st.pend_exit = False

            # 2. New entry at the open, sized from the previous bar's equity
            if st.pend_dir:
                d = st.pend_dir
                entry = c.o * (1 + d * slip)
                risk_amt = equity_prev * risk_pct / 100.0
                qty = position_qty(equity_prev, risk_pct, st.pend_risk, entry, cfg) if equity_prev > 0 else 0.0
                if qty > 0:
                    fee = qty * entry * taker
                    cash -= fee
                    st.trade = SimTrade(symbol=s, direction=d, signal_time=st.pend_time, entry_time=t,
                                        entry=entry, stop=st.pend_ref - d * st.pend_risk, risk=st.pend_risk,
                                        qty=qty, risk_amt=risk_amt, pnl=-fee)
                st.pend_dir = 0

            # 3. Stop inside the bar
            tr = st.trade
            if tr:
                d = tr.direction
                if d * c.o <= d * tr.stop:
                    close_trade(st, t, c.o * (1 - d * s_slip), "Stop (gap)")
                elif (c.l <= tr.stop) if d == 1 else (c.h >= tr.stop):
                    close_trade(st, t, tr.stop * (1 - d * s_slip), "Stop")

            # 5. Trend flip at the close: orders for the next open
            if bar.flip:
                if st.trade:
                    st.pend_exit = True
                allowed = cfg.allow_long if bar.flip == 1 else cfg.allow_short
                if start_ms <= t <= end_ms and allowed and bar.tradable and not is_flat(bar, cfg):
                    st.pend_dir, st.pend_ref, st.pend_risk, st.pend_time = bar.flip, bar.close, bar.risk, t

        open_pnl = notional = 0.0
        n_open = 0
        for st in state.values():
            if st.trade and st.mark is not None:
                open_pnl += st.trade.qty * (st.mark - st.trade.entry) * st.trade.direction
                notional += st.trade.qty * st.mark
                n_open += 1
        equity = cash + open_pnl
        if t >= start_ms:
            peak = max(peak, equity)
            max_dd = max(max_dd, (peak - equity) / peak * 100 if peak > 0 else 0.0)
            max_lev = max(max_lev, notional / equity if equity > 0 else 0.0)
            max_open = max(max_open, n_open)
        equity_prev = equity

    return BacktestResult(capital=capital, equity=equity_prev, trades=closed,
                          open_trades=[st.trade for st in state.values() if st.trade],
                          max_dd_pct=max_dd, max_leverage=max_lev, max_open=max_open,
                          trends={s: (bars[s][-1].trend if bars[s] else 0) for s in symbols})
