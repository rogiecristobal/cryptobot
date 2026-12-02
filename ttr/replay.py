"""
Replay the TTR strategy on Bitunix 4h history, the same way the Pine script's
portfolio backtest does, to compare with its table on TradingView.

    python -m ttr.replay --from 2026-11-01
    python -m ttr.replay --from 2026-06-01 --symbols ZEC,EVAA --capital 300 --risk 3

Uses the TTR_* settings from .env (or the defaults) and needs no API keys.
History before --from is loaded too (warm-up), as TradingView has it.
Results differ a little from TradingView: Bitunix candles are not the BYBIT
feed the Pine script's default coins use.
"""
import argparse
import calendar
import math
import sys
import time

from ttr import config as ttr_config
from ttr import market
from ttr import strategy as s

WARMUP_CANDLES = 1000


def _ms(date: str) -> int:
    return calendar.timegm(time.strptime(date, "%Y-%m-%d")) * 1000


def _fmt(ms) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.gmtime(ms / 1000)) if ms else "-"


def _pct(x) -> str:
    return "—" if x is None else f"{x:+.1f}%"


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--from", dest="start", required=True, help="first day trades may open, YYYY-MM-DD (UTC)")
    ap.add_argument("--to", dest="end", help="no new trades after this day, YYYY-MM-DD (UTC)")
    ap.add_argument("--symbols", help="comma list, default TTR_SYMBOLS")
    ap.add_argument("--capital", type=float, default=300.0, help="starting capital (Pine default 300)")
    ap.add_argument("--risk", type=float, help="risk %% per trade, default TTR_RISK_PCT")
    ap.add_argument("--trades", action="store_true", help="list every trade")
    args = ap.parse_args(argv)

    cfg = ttr_config.load()
    if args.symbols:
        cfg.symbols = ttr_config.parse_symbols(args.symbols)
    if args.risk is not None:
        cfg.risk_pct = args.risk
    cfg.validate()
    start = _ms(args.start)
    end = _ms(args.end) + 24 * 3600 * 1000 - 1 if args.end else None
    since = start - WARMUP_CANDLES * s.CANDLE_MS

    session = market.new_session()
    data = {}
    for sym in cfg.symbols:
        cs = market.fetch_history(session, sym, since_ms=since)
        if not cs:
            print(f"{sym}: no candles from Bitunix", file=sys.stderr)
            continue
        if not market.gap_free(cs):
            print(f"{sym}: warning — gaps in Bitunix candles", file=sys.stderr)
        data[sym] = cs
        print(f"{sym}: {len(cs)} candles {_fmt(cs[0].t)} → {_fmt(cs[-1].t)} UTC")
    if not data:
        return 1

    res = s.backtest(data, cfg, start_ms=start, end_ms=end, capital=args.capital)
    st = res.stats(res.trades)
    last_t = max(cs[-1].t for cs in data.values()) + s.CANDLE_MS
    years = (last_t - start) / (365.25 * 24 * 3600 * 1000)
    cagr = (math.pow(res.equity / res.capital, 1 / years) - 1) * 100 if years >= 0.25 and res.equity > 0 else None
    pf = st["profit_factor"]

    print(f"\nTTR Portfolio · {len(data)} coins · 4H · since {args.start} · risk {cfg.risk_pct}%")
    print(f"Start capital   ${res.capital:,.0f}        Equity now     ${res.equity:,.0f}")
    print(f"Net profit      {_pct(res.net_pct):<14}CAGR           {_pct(cagr)}")
    print(f"Max drawdown    -{res.max_dd_pct:.1f}%{'':<8}Profit factor  "
          f"{'—' if pf is None else ('∞' if pf == math.inf else f'{pf:.2f}')}")
    win_rate = "—" if st["win_rate"] is None else f"{st['win_rate']:.1f}%"
    print(f"Win rate        {win_rate:<14}Closed trades  {st['trades']}")
    print(f"Max leverage    {res.max_leverage:.2f}x{'':<9}Most open      {res.max_open}")
    print(f"\n{'Coin':<14}{'Trend':<7}{'Position':<16}{'Trades':>7}{'Win %':>7}{'Net P&L':>11}{'Avg R':>8}")
    open_by = {t.symbol: t for t in res.open_trades}
    for sym in data:
        ts = [t for t in res.trades if t.symbol == sym]
        cst = res.stats(ts)
        o = open_by.get(sym)
        if o:
            mark = data[sym][-1].c
            open_r = o.qty * (mark - o.entry) * o.direction / o.risk_amt
            pos = f"{'Long' if o.direction == 1 else 'Short'} {open_r:+.2f}R"
        else:
            pos = "Flat"
        trend = {1: "Bull", -1: "Bear"}.get(res.trends.get(sym, 0), "—")
        win = "—" if cst["win_rate"] is None else f"{cst['win_rate']:.0f}%"
        avg_r = "—" if cst["avg_r"] is None else f"{cst['avg_r']:+.2f}R"
        print(f"{sym:<14}{trend:<7}{pos:<16}{cst['trades']:>7}{win:>7}{cst['net']:>+11,.0f}{avg_r:>8}")
    print(f"\nCosts: taker {cfg.taker_fee_pct}% · slippage {cfg.slippage_pct}% (+{cfg.stop_slippage_pct}% on stops)"
          f" · exit on trend flip · fixed stop · equity includes open trades")

    if args.trades:
        print(f"\n{'Coin':<14}{'Side':<6}{'Signal':<17}{'Entry':<17}{'Entry px':>12}{'Stop':>12}"
              f"  {'Exit':<17}{'Exit px':>12} {'Reason':<11}{'P&L':>9}{'R':>7}")
        for t in sorted(res.trades + res.open_trades, key=lambda t: t.entry_time):
            print(f"{t.symbol:<14}{'Long' if t.direction == 1 else 'Short':<6}{_fmt(t.signal_time):<17}"
                  f"{_fmt(t.entry_time):<17}{t.entry:>12.6g}{t.stop:>12.6g}  {_fmt(t.exit_time):<17}"
                  f"{(t.exit or 0):>12.6g} {t.reason or 'open':<11}{t.pnl:>+9.2f}{t.r:>+7.2f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
