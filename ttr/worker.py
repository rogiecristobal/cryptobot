"""
The TTR background worker.

It runs in a daemon thread inside the existing bot's process (see start()).
Every TICK_SECONDS it:
  1. tops up each coin's closed 4h candles (UTC-aligned) from Bitunix,
  2. checks the worker's positions: gone -> stopped out (P&L read from
     Bitunix position history); SL missing -> put back,
  3. for each coin with a newly closed candle, recomputes the trend
     (strategy.evaluate) and acts on a flip:
       - holding a position and a flip happened since -> close it at market,
       - the newest candle flipped -> enter the new direction at market with
         the SL attached (unless paused, late or not allowed),
  4. every 5 minutes reconciles saved trades with Bitunix.

At first start each coin just records its newest candle: no entry until the
next flip (a trend that started before the bot saw it is never joined).

Scheduling is by the UTC clock (corrected for drift against Bitunix), so after
the phone wakes from sleep the worker sees where the clock is: missed flips
still close positions, but an entry more than TTR_LATE_ENTRY_MINUTES after its
candle closed is skipped.

Nothing here may raise out of the thread: each step catches its own errors,
and start() wraps the loop in a restart loop with backoff.
"""
import logging
import logging.handlers
import os
import threading
import time
from typing import Callable, List, Optional

from ttr import config as ttr_config
from ttr import strategy as s
from ttr.store import Store

log = logging.getLogger("ttr")

TICK_SECONDS = 20
POSITION_CHECK_SECONDS = 60
RECONCILE_SECONDS = 300
PROTECT_WAIT_SECONDS = 10       # the SL must be visible on Bitunix this soon after the fill
CLOSE_WAIT_SECONDS = 15         # a flash close must be gone from Bitunix this soon
WAIT_STEP_SECONDS = 1.5
TIME_SYNC_SECONDS = 1800
ERROR_COOLDOWN_SECONDS = 900    # at most one Telegram error per kind per 15 minutes
SETTLE_GIVE_UP_SECONDS = 3600   # record an estimated P&L if Bitunix history never lists the close
HISTORY_CANDLES = 1000
KEEP_CANDLES = 1500
CLOSE_GRACE_MS = 5000           # treat a candle as closed 5s after its close time
SIDE = {1: "LONG", -1: "SHORT"}


def setup_logging():
    """ttr.log: rotates at ~5 MB, keeps 3 old files. Warnings and errors also go to bot.log."""
    if any(isinstance(h, logging.handlers.RotatingFileHandler) for h in log.handlers):
        return
    os.makedirs(ttr_config.LOG_DIR, exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(ttr_config.LOG_PATH, maxBytes=5 * 1024 * 1024,
                                                   backupCount=3, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    # Propagate to the bot's root handlers (bot.log + console) only from WARNING up.
    log.propagate = False
    root_fwd = _RootForwarder()
    root_fwd.setLevel(logging.WARNING)
    log.addHandler(root_fwd)


class _RootForwarder(logging.Handler):
    def emit(self, record):
        for h in logging.getLogger().handlers:
            if record.levelno >= h.level:
                h.handle(record)


def _fmt_time(ms: Optional[int]) -> str:
    return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(ms / 1000)) if ms else "-"


def _money(x: Optional[float]) -> str:
    if x is None:
        return "-"
    return f"{'-' if x < 0 else '+'}${abs(x):,.2f}"


class TTRWorker:
    def __init__(self, cfg: ttr_config.TTRConfig, store: Store, notify: Callable[[str], None],
                 exchange, market_data, bot_cfg, clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep):
        self.cfg = cfg
        self.store = store
        self._send = notify
        self.ex = exchange
        self.market = market_data
        self.bot_cfg = bot_cfg      # the bot's config: MAX_RISK_PERCENT, DEFAULT_MARGIN_MODE, leverage_for_price
        self.clock = clock
        self.sleep = sleep
        self.drift = 0.0            # local clock minus Bitunix, seconds
        self.candles = {}           # symbol -> [Candle] closed only, oldest first
        self.lock = threading.RLock()
        self._last_error = {}
        self._last_position_check = 0.0
        self._last_reconcile = 0.0
        self._last_time_sync = 0.0
        self._started = False

    # ---------- basics ----------

    def now_ms(self) -> int:
        return int((self.clock() - self.drift) * 1000)

    def notify(self, text: str):
        log.info("TG: %s", text.replace("\n", " | "))
        try:
            self._send(f"[TTR] {text}")
        except Exception as e:
            log.warning("Telegram send failed: %s", e)

    def error(self, kind: str, text: str):
        """Log every error; tell Telegram at most once per kind per 15 minutes."""
        log.error("%s: %s", kind, text)
        now = time.time()
        if now - self._last_error.get(kind, 0) >= ERROR_COOLDOWN_SECONDS:
            self._last_error[kind] = now
            self.notify(f"⚠️ {text}")

    @property
    def paused(self) -> bool:
        return bool(self.store.get("paused", False))

    def _px(self, sym: str, x) -> str:
        return "-" if x is None else self.ex.fmt_price(sym, x)

    # ---------- startup ----------

    def startup(self):
        setup_logging()
        cfg = self.cfg
        log.info("Starting TTR worker: %s", cfg.summary())
        log.info("Bot limits: MAX_RISK_PERCENT=%s DEFAULT_MARGIN_MODE=%s LEVERAGE_TIERS=%s",
                 self.bot_cfg.MAX_RISK_PERCENT, self.bot_cfg.DEFAULT_MARGIN_MODE,
                 getattr(self.bot_cfg, "LEVERAGE_TIERS_RAW", "?"))
        self._sync_time(force=True)
        try:
            acct = self.ex.account()
            log.info("Account: equity %.2f (wallet %.2f, uPnL %.2f), available %.2f, position mode %s",
                     acct["equity"], acct["wallet"], acct["unrealized_pnl"], acct["available"],
                     self.ex.position_mode())
        except Exception as e:
            self.error("account", f"Could not read the Bitunix account: {e}")
            acct = None

        trend_lines = []
        now = self.now_ms()
        for sym in cfg.symbols:
            try:
                inst = self.ex.instrument(sym)
                log.info("%s: status %s api %s min qty %s qty decimals %s price decimals %s max leverage %sx",
                         sym, inst["status"], inst["api"], inst["min_qty"], inst["qty_decimals"],
                         inst["price_decimals"], inst["max_leverage"])
                if inst["status"] != "OPEN" or not inst["api"]:
                    self.error(f"tradable:{sym}", f"{sym} is not API-tradable on Bitunix right now "
                                                  f"(status {inst['status']}) — its entries will fail.")
            except Exception as e:
                self.error(f"instrument:{sym}", f"{sym}: could not read instrument info: {e}")
            try:
                self.candles[sym] = self.market.history(sym, HISTORY_CANDLES, now, CLOSE_GRACE_MS)
            except Exception as e:
                self.error(f"load:{sym}", f"{sym}: could not load candle history: {e}")
                continue
            cs = self.candles[sym]
            if len(cs) < cfg.warmup_candles() + 50:
                self.notify(f"⚠️ {sym}: only {len(cs)} closed 4h candles from Bitunix — the trend may not "
                            f"have settled yet.")
            if not cs:
                continue
            bars = s.evaluate(cs, cfg)
            last = bars[-1]
            log.info("%s: %d candles, last %s close %s trend %s alma %s atr %s", sym, len(cs),
                     _fmt_time(last.t), last.close, last.trend, last.alma, last.atr)
            trend_lines.append(f"{sym} {self._trend_name(last.trend)}")
            key = f"last_candle:{sym}"
            if self.store.get(key) is None:
                # First run for this coin: wait for the next flip.
                self.store.set(key, cs[-1].t)
                log.info("%s: first run — waiting for the next trend flip", sym)

        self.reconcile(startup=True)
        active = self.store.active_trades()
        for t in active:
            log.info("Open TTR trade: %s %s qty %s entry %s stop %s status %s position %s", t["symbol"],
                     SIDE[t["direction"]], t["qty"], t["entry_price"], t["stop"], t["status"], t["position_id"])
        self.notify(
            "🟢 TTR worker started (LIVE)" + (" — PAUSED" if self.paused else "")
            + (f"\nAccount equity ${acct['equity']:,.2f}" if acct else "")
            + f" | open TTR trades {len(active)}"
            + f"\nTrends: {', '.join(trend_lines) or '-'}"
            + "\nNew coins wait for their next trend flip before entering."
            + f"\n{cfg.summary()}")
        self._started = True

    @staticmethod
    def _trend_name(trend: int) -> str:
        return {1: "Bull", -1: "Bear"}.get(trend, "—")

    # ---------- loop ----------

    def run(self, stop: threading.Event):
        if not self._started:
            self.startup()
        while not stop.is_set():
            try:
                with self.lock:
                    self.tick()
            except Exception as e:
                log.exception("tick failed")
                self.error("tick", f"Worker loop error: {e}")
            stop.wait(TICK_SECONDS)

    def tick(self):
        self._sync_time()
        now = self.now_ms()
        for sym in self.cfg.symbols:
            try:
                self._update_candles(sym, now)
            except Exception as e:
                self.error(f"candles:{sym}", f"{sym}: candle update failed: {e}")
        try:
            self.check_positions()
        except Exception as e:
            log.exception("position check failed")
            self.error("positions", f"Position check failed: {e}")
        for sym in self.cfg.symbols:
            try:
                self._process_symbol(sym, now)
            except Exception as e:
                log.exception("processing failed for %s", sym)
                self.error(f"signal:{sym}", f"{sym}: signal processing failed: {e}")
        if time.time() - self._last_reconcile >= RECONCILE_SECONDS:
            self.reconcile()
        try:
            self.settle()
        except Exception as e:
            self.error("settle", f"Recording closed trades failed: {e}")

    def _sync_time(self, force: bool = False):
        if not force and time.time() - self._last_time_sync < TIME_SYNC_SECONDS:
            return
        self._last_time_sync = time.time()
        drift = self.ex.clock_drift_seconds()
        if drift is None:
            log.warning("Could not measure clock drift against Bitunix — using the device clock")
            return
        self.drift = drift
        log.info("Clock drift vs Bitunix: %+.1fs (candle timing corrected)", drift)
        if abs(drift) > 5:
            self.error("clock", f"Device clock is {drift:+.0f}s off Bitunix time. Candle timing is corrected, "
                                f"but signed requests may be rejected — sync the device clock.")

    # ---------- candles ----------

    def _update_candles(self, sym: str, now: int):
        expected = s.last_closed_open_time(now, CLOSE_GRACE_MS)
        cs = self.candles.get(sym)
        if not cs:
            self.candles[sym] = self.market.history(sym, HISTORY_CANDLES, now, CLOSE_GRACE_MS)
            return
        if cs[-1].t >= expected:
            return
        missing = (expected - cs[-1].t) // s.CANDLE_MS
        if missing > 150:  # asleep a long time: reload the whole window
            self.candles[sym] = self.market.history(sym, HISTORY_CANDLES, now, CLOSE_GRACE_MS)
            return
        page = self.market.recent(sym, int(missing) + 3)
        new = [c for c in page if c.t > cs[-1].t and s.is_closed(c.t, now, CLOSE_GRACE_MS)]
        if new and (new[0].t != cs[-1].t + s.CANDLE_MS
                    or any(b.t - a.t != s.CANDLE_MS for a, b in zip(new, new[1:]))):
            log.warning("%s: gap in candles after %s — reloading history", sym, _fmt_time(cs[-1].t))
            self.candles[sym] = self.market.history(sym, HISTORY_CANDLES, now, CLOSE_GRACE_MS)
            return
        if new:
            cs.extend(new)
            del cs[:-KEEP_CANDLES]
            c = new[-1]
            log.info("%s: new closed candle %s O%s H%s L%s C%s", sym, _fmt_time(c.t), c.o, c.h, c.l, c.c)

    # ---------- flips: exits and entries ----------

    def _process_symbol(self, sym: str, now: int):
        cs = self.candles.get(sym)
        if not cs:
            return
        key = f"last_candle:{sym}"
        processed = self.store.get(key)
        last = cs[-1]
        if processed is None:
            self.store.set(key, last.t)
            return
        if last.t <= processed:
            return
        bars = s.evaluate(cs, self.cfg)
        new = [b for b in bars if b.t > processed]
        latest = bars[-1]
        log.info("%s: candle %s close %s alma %s dev %s atr %s slope %s trend %s flip %s", sym,
                 _fmt_time(latest.t), latest.close, latest.alma, latest.dev, latest.atr, latest.slope,
                 latest.trend, latest.flip)

        flips = [b for b in new if b.flip]
        if flips and self.store.get(f"flip_notified:{sym}") != flips[-1].t:
            # Once per flip, even if the close below has to be retried on later ticks.
            self.store.set(f"flip_notified:{sym}", flips[-1].t)
            f = flips[-1]
            self.notify(f"🔀 {sym} trend flipped to {self._trend_name(f.flip).upper()} on the "
                        f"{_fmt_time(f.t)} 4h candle (close {self._px(sym, f.close)})"
                        + (f" — {len(flips)} flips while offline" if len(flips) > 1 else ""))

        t = self.store.active_trade(sym)
        if t and flips:
            # Pine: an opposite flip closes the trade at the next open.
            if t["status"] == "pending":
                self.error(f"pending:{sym}", f"{sym}: trend flipped while the entry is still unconfirmed — "
                                             f"will retry once reconcile resolves it.")
                return
            if not self.close_trade(t, "Trend flip"):
                return  # retried next tick; never enter while the old position may be open

        if latest.flip:
            self._maybe_enter(sym, latest, now)
        # Only reached when nothing raised: a network error retries on the next tick
        # (the late rule then stops a stale entry).
        self.store.set(key, last.t)

    def _signal_text(self, sym: str, bar: s.Bar) -> str:
        return (f"{sym} {SIDE[bar.flip]} — 4h candle {_fmt_time(bar.t)}\n"
                f"Close {self._px(sym, bar.close)} | ATR {self._px(sym, bar.atr)} | "
                f"stop {self._px(sym, bar.stop)} (risk {self._px(sym, bar.risk)})")

    def _skip(self, sym: str, bar: s.Bar, reason: str):
        log.info("%s entry skipped: %s", sym, reason)
        self.notify(f"⏭️ Entry skipped — {reason}\n{self._signal_text(sym, bar)}")

    def _maybe_enter(self, sym: str, bar: s.Bar, now: int):
        cfg = self.cfg
        allowed = cfg.allow_long if bar.flip == 1 else cfg.allow_short
        client_id = f"ttr{sym}{bar.t // 1000}"
        late_min = (now - (bar.t + s.CANDLE_MS)) / 60000
        if self.store.trade_by_client_id(client_id):
            log.info("%s: entry for this candle already handled", sym)
        elif not allowed:
            log.info("%s: %s entries are off (TTR_ALLOW_%s=false)", sym, SIDE[bar.flip], SIDE[bar.flip])
        elif s.is_flat(bar, cfg):
            self._skip(sym, bar, f"FLAT ribbon (|slope| {abs(bar.slope or 0):.3f} below TTR_FLAT_SLOPE "
                                 f"{cfg.flat_slope})")
        elif not bar.tradable:
            self._skip(sym, bar, "stop distance could not be worked out (not enough history)")
        elif late_min > cfg.late_entry_minutes:
            self._skip(sym, bar, f"too late ({late_min:.0f} min after the candle closed; limit "
                                 f"{cfg.late_entry_minutes} min)")
        elif self.paused:
            self._skip(sym, bar, "worker paused (/ttr_resume to resume)")
        elif self.store.active_trade(sym):
            self._skip(sym, bar, "the worker still has a trade on this coin")
        else:
            self._enter(sym, bar, client_id)

    def _pick_leverage(self, sym: str, price: float, stop: float):
        """Leverage and margin mode exactly as /place picks them (LEVERAGE_TIERS, DEFAULT_MARGIN_MODE)."""
        margin = "ISOLATED" if self.bot_cfg.DEFAULT_MARGIN_MODE.startswith("ISOLAT") else "CROSS"
        lev = self.bot_cfg.leverage_for_price(price)
        why = f"auto for price {price:g}"
        if margin == "ISOLATED":
            # Keep isolated liquidation at least twice the SL distance away.
            dist = abs(price - stop) / price
            cap = max(1, int(1 / (2 * dist))) if dist > 0 else lev
            if cap < lev:
                lev, why = cap, "lowered so isolated liquidation stays well past the SL"
        max_lev = self.ex.max_leverage(sym)
        if max_lev and lev > max_lev:
            lev, why = max_lev, f"Bitunix max {max_lev}x"
        return int(lev), margin, why

    def _enter(self, sym: str, bar: s.Bar, client_id: str):
        cfg, ex, d = self.cfg, self.ex, bar.flip
        foreign = ex.foreign_activity(sym)
        if foreign:
            self._skip(sym, bar, "position/order on Bitunix not created by TTR: " + "; ".join(foreign))
            return
        price = ex.last_price(sym)
        stop = ex.round_price(sym, bar.stop)
        if stop <= 0 or ((price <= stop) if d == 1 else (price >= stop)):
            self._skip(sym, bar, f"price {self._px(sym, price)} is already past the stop")
            return
        acct = ex.account()
        equity = acct["equity"]
        if equity <= 0:
            self._skip(sym, bar, f"account equity is ${equity:,.2f}")
            return
        risk_amount = equity * cfg.risk_pct / 100
        qty = ex.round_qty(sym, s.position_qty(equity, cfg.risk_pct, bar.risk, price, cfg))
        if qty <= 0:
            self._skip(sym, bar, "position size rounds to 0")
            return
        cost = s.cost_per_unit(price, cfg)
        loss_at_stop = qty * (abs(price - stop) + cost)
        loss_pct = loss_at_stop / equity * 100
        if loss_pct > self.bot_cfg.MAX_RISK_PERCENT:
            self._skip(sym, bar, f"a stop-out would lose ${loss_at_stop:,.2f} ({loss_pct:.2f}% of ${equity:,.2f}) "
                                 f"with qty {qty} (Bitunix minimum size or a gap from the signal close), above "
                                 f"MAX_RISK_PERCENT {self.bot_cfg.MAX_RISK_PERCENT}%")
            return
        lev, margin, why = self._pick_leverage(sym, price, stop)
        value = qty * price
        need = value / lev + 2 * value * cfg.taker_fee_pct / 100
        if need > acct["available"]:
            self._skip(sym, bar, f"not enough available margin (${acct['available']:,.2f}, needs ~${need:,.2f} "
                                 f"at {lev}x for ${value:,.2f})")
            return
        ex.prepare_symbol(sym, lev, margin)
        tid = self.store.insert_trade(
            client_id=client_id, symbol=sym, direction=d, status="pending", candle_time=bar.t,
            signal_close=bar.close, atr=bar.atr, risk_dist=bar.risk, stop=stop, equity=equity,
            risk_amount=risk_amount, qty=qty, leverage=lev, margin_mode=margin)
        self.notify(f"📈 Entering {self._signal_text(sym, bar)}\n"
                    f"Qty {qty} (~${value:,.2f}) | loss at stop ~${loss_at_stop:,.2f} ({loss_pct:.2f}% of "
                    f"${equity:,.2f}; target {cfg.risk_pct}%) | {lev}x {margin} ({why})")
        side = "BUY" if d == 1 else "SELL"
        try:
            order_id = ex.place_entry(sym, side, qty, stop, client_id)
        except Exception as e:
            existing = None
            try:
                existing = ex.find_order(sym, client_id)
            except Exception:
                pass
            if not existing:
                self.store.update_trade(tid, status="failed", note=f"entry failed: {e}")
                self.error(f"entry:{sym}", f"{sym}: entry order FAILED: {e}")
                return
            order_id = existing["order_id"]
        self.store.update_trade(tid, order_id=order_id)
        try:
            self._confirm_fill_and_protect(tid)
        except Exception as e:
            # The SL is attached to the order itself; reconcile finishes recording the fill.
            self.error(f"confirm:{sym}", f"{sym}: entry sent (order {order_id}) but checking the fill failed: {e} "
                                         f"— the next reconcile re-checks it.")

    def _sl_ok(self, pos: dict, stop: float) -> bool:
        return pos["stop_loss"] > 0 and all(abs(p - stop) <= abs(stop) * 1e-9 for p in pos["sl_prices"])

    def _confirm_fill_and_protect(self, tid: int):
        """After the market entry: wait up to 10s for the position with its SL; fix it or close it."""
        t = self.store.trade(tid)
        sym = t["symbol"]
        for attempt in range(int(PROTECT_WAIT_SECONDS / WAIT_STEP_SECONDS) + 1):
            pos = self.ex.position(sym)
            if pos and self._sl_ok(pos, t["stop"]):
                break
            if attempt < int(PROTECT_WAIT_SECONDS / WAIT_STEP_SECONDS):
                self.sleep(WAIT_STEP_SECONDS)
        if not pos:
            order = self.ex.find_order(sym, t["client_id"])
            status = (order or {}).get("status", "")
            if order is None or "CANCEL" in status or "REJECT" in status:
                self.store.update_trade(tid, status="failed", note=f"no fill (order status {status or 'not found'})")
                self.error(f"nofill:{sym}", f"{sym}: market entry did not fill (status {status or 'not found'}).")
            else:
                log.warning("%s: order %s status %s but no position yet — reconcile will re-check",
                            sym, t["order_id"], status)
            return
        self.store.update_trade(tid, status="open", entry_price=pos["avg_price"], qty=pos["size"],
                                entry_time=self.now_ms(), position_id=pos["position_id"])
        r_dist = abs(pos["avg_price"] - t["stop"])
        self.notify(f"✅ {SIDE[t['direction']]} {sym} filled: {pos['size']:g} @ {self._px(sym, pos['avg_price'])} "
                    f"(~${pos['size'] * pos['avg_price']:,.2f}) | SL {self._px(sym, t['stop'])} "
                    f"({r_dist / pos['avg_price'] * 100:.2f}% away)")
        if self._sl_ok(pos, t["stop"]):
            self.store.update_trade(tid, protected=1)
            log.info("%s: SL %s confirmed on Bitunix", sym, pos["sl_prices"])
            return
        self._protect(tid)

    def _protect(self, tid: int) -> bool:
        """Put the SL on the position; if that fails after retries, close at market and alert."""
        t = self.store.trade(tid)
        sym = t["symbol"]
        last_err = None
        for attempt in range(3):
            try:
                self.ex.ensure_sl(sym, t["stop"])
                pos = self.ex.position(sym)
                if pos is None:
                    return True  # closed meanwhile; the position check records it
                if self._sl_ok(pos, t["stop"]):
                    self.store.update_trade(tid, protected=1)
                    self.notify(f"🛡️ {sym}: SL {self._px(sym, t['stop'])} was missing or different on Bitunix — "
                                f"placed and confirmed.")
                    return True
                last_err = f"SL still not right (SL on Bitunix {pos['sl_prices']})"
            except Exception as e:
                last_err = str(e)
            self.sleep(2 * (attempt + 1))
        try:
            self.store.update_trade(tid, status="closing", exit_reason="Unprotected")
            self.ex.close_position(sym)
            self.notify(f"🚨 {sym}: could not place the SL ({last_err}). Position CLOSED at market.")
        except Exception as e:
            self.error(f"unprotected:{sym}", f"🚨 {sym}: NO SL on Bitunix ({last_err}) and closing FAILED: "
                                             f"{e}. Close it in the Bitunix app NOW.")
        return False

    # ---------- exits ----------

    def close_trade(self, t: dict, reason: str) -> bool:
        """Market-close the worker's position and wait until Bitunix shows it gone. True once gone."""
        sym = t["symbol"]
        pos = self.ex.position(sym)
        if not pos or (t["position_id"] and pos["position_id"] != t["position_id"]):
            # Already gone (e.g. the SL fired just before the flip). Never flash-close
            # a position that isn't the worker's.
            if t["status"] == "open":
                reason = f"Stop loss (before the {reason.lower()})"
            self.store.update_trade(t["id"], status="settling", exit_reason=reason, exit_time=self.now_ms())
            log.info("%s: position already gone when closing (%s)", sym, reason)
            self.settle()
            return True
        self.store.update_trade(t["id"], status="closing", exit_reason=reason)
        try:
            self.ex.close_position(sym)
        except Exception as e:
            self.error(f"close:{sym}", f"{sym}: closing the {SIDE[t['direction']]} ({reason}) FAILED: {e} — "
                                       f"retrying. Check Bitunix.")
            return False
        for attempt in range(int(CLOSE_WAIT_SECONDS / WAIT_STEP_SECONDS) + 1):
            pos = self.ex.position(sym)
            if not pos or (t["position_id"] and pos["position_id"] != t["position_id"]):
                break
            if attempt == int(CLOSE_WAIT_SECONDS / WAIT_STEP_SECONDS):
                self.error(f"close:{sym}", f"{sym}: close sent ({reason}) but Bitunix still shows the position — "
                                           f"retrying. Check Bitunix.")
                return False
            self.sleep(WAIT_STEP_SECONDS)
        try:
            self.ex.cancel_position_tpsl(sym, t["position_id"])
        except Exception as e:
            log.warning("%s: TP/SL cancel after close: %s", sym, e)
        self.store.update_trade(t["id"], status="settling", exit_time=self.now_ms())
        log.info("%s: position closed (%s)", sym, reason)
        self.settle()
        return True

    def check_positions(self, force: bool = False):
        """Every 60s: a worker position that's gone was stopped out (or closed in the app)."""
        if not force and time.time() - self._last_position_check < POSITION_CHECK_SECONDS:
            return
        trades = [t for t in self.store.active_trades() if t["status"] in ("open", "closing")]
        if not trades:
            self._last_position_check = time.time()
            return
        raw_by_symbol = {p.get("symbol"): p for p in self.ex.raw_positions()}
        self._last_position_check = time.time()
        for t in trades:
            sym = t["symbol"]
            raw = raw_by_symbol.get(sym)
            if raw and (not t["position_id"] or str(raw.get("positionId")) == str(t["position_id"])):
                if t["status"] == "open" and not t["protected"]:
                    self._protect(t["id"])
                continue
            # Gone (or replaced by a different position): confirm before acting.
            self.sleep(2)
            again = self.ex.position(sym)
            if again and (not t["position_id"] or again["position_id"] == t["position_id"]):
                continue  # a brief gap in Bitunix's answer, not a close
            reason = t["exit_reason"] or "Stop loss"
            self.store.update_trade(t["id"], status="settling", exit_reason=reason, exit_time=self.now_ms())
            log.info("%s: position gone (%s)", sym, reason)
        self.settle()

    def settle(self):
        """Record the P&L of closed positions from Bitunix position history."""
        for t in self.store.settling_trades():
            sym = t["symbol"]
            try:
                hp = self.ex.history_position(sym, t["position_id"])
            except Exception as e:
                log.warning("%s: position history failed: %s", sym, e)
                hp = None
            if hp:
                log.info("%s closed position history: %s", sym, hp["raw"])
                fees = abs(hp["fee"])
                funding = hp["funding"]
                # realizedPNL excludes fees and funding (Bitunix docs); funding is signed (+ = received).
                pnl = hp["realized_pnl"] - fees + funding
                self._finish(t, hp["close_price"], hp["close_time"], pnl, fees, funding, note=None)
            elif time.time() - (t["updated_at"] or 0) > SETTLE_GIVE_UP_SECONDS:
                price = self._estimate_exit(t)
                pnl = (price - t["entry_price"]) * t["qty"] * t["direction"] if t["entry_price"] and t["qty"] else 0.0
                fees = (t["entry_price"] or 0) * (t["qty"] or 0) * self.cfg.taker_fee_pct / 100 * 2
                self._finish(t, price, t["exit_time"] or self.now_ms(), pnl - fees, fees, 0.0,
                             note="estimated: Bitunix history never listed the close")

    def _estimate_exit(self, t: dict) -> float:
        if (t["exit_reason"] or "").startswith("Stop"):
            return t["stop"]
        try:
            return self.ex.last_price(t["symbol"])
        except Exception:
            return t["entry_price"] or t["stop"]

    def _finish(self, t: dict, exit_price: float, exit_time: int, pnl: float, fees: float, funding: float,
                note: Optional[str]):
        sym = t["symbol"]
        r = pnl / t["risk_amount"] if t["risk_amount"] else 0.0
        reason = t["exit_reason"] or "Closed"
        if reason == "Stop loss" and t["entry_price"]:
            # Labelled from where it closed: an SL fill lands near the stop.
            if abs(exit_price - t["stop"]) > abs(exit_price - t["entry_price"]):
                reason = "Closed outside the bot"
        self.store.update_trade(t["id"], status="closed", exit_price=exit_price, exit_time=exit_time,
                                exit_reason=reason, pnl=pnl, fees=fees, funding=funding, r_mult=r,
                                note=note or t["note"])
        icon = "🎯" if pnl >= 0 else "🛑"
        funding_txt = f", funding {_money(funding)}" if funding else ""
        try:
            equity_txt = f"\nAccount equity ${self.ex.account()['equity']:,.2f}"
        except Exception:
            equity_txt = ""
        self.notify(f"{icon} {SIDE[t['direction']]} {sym} closed — {reason} @ {self._px(sym, exit_price)}\n"
                    f"P&L {_money(pnl)} ({r:+.2f}R) after fees ${fees:,.4f}{funding_txt}"
                    + (f"\n({note})" if note else "") + equity_txt)

    # ---------- reconcile ----------

    def reconcile(self, startup: bool = False):
        """Compare saved trades with Bitunix: fills, positions and SLs. Fix and report."""
        self._last_reconcile = time.time()
        issues = []
        mine = set()
        for t in self.store.active_trades():
            sym = t["symbol"]
            mine.add(sym)
            try:
                if t["status"] == "pending":
                    pos = self.ex.position(sym)
                    order = self.ex.find_order(sym, t["client_id"])
                    if pos:
                        issues.append(f"{sym}: entry had filled but wasn't recorded — recorded now")
                        if not t["order_id"] and order:
                            self.store.update_trade(t["id"], order_id=order["order_id"])
                        self._confirm_fill_and_protect(t["id"])
                    elif order is None or "CANCEL" in order["status"] or "REJECT" in order["status"]:
                        self.store.update_trade(t["id"], status="failed", note="entry never filled")
                        issues.append(f"{sym}: entry order never filled — trade dropped")
                    continue
                pos = self.ex.position(sym)
                if not pos:
                    continue  # the position check records the close
                if t["position_id"] and pos["position_id"] != t["position_id"]:
                    continue  # ours is gone; the position check records it
                if t["status"] == "closing":
                    issues.append(f"{sym}: a close was requested but the position is still open — closing again")
                    self.close_trade(t, t["exit_reason"] or "Close retry")
                    continue
                if t["qty"] and abs(pos["size"] - t["qty"]) > t["qty"] * 1e-6:
                    issues.append(f"{sym}: Bitunix size {pos['size']:g} differs from saved {t['qty']:g} "
                                  f"(changed in the app?) — saved size updated")
                    self.store.update_trade(t["id"], qty=pos["size"])
                if not self._sl_ok(pos, t["stop"]):
                    issues.append(f"{sym}: SL on Bitunix {pos['sl_prices'] or 'none'} differs from the "
                                  f"strategy stop {self._px(sym, t['stop'])} — resetting")
                    self.store.update_trade(t["id"], protected=0)
                    self._protect(t["id"])
            except Exception as e:
                issues.append(f"{sym}: reconcile failed: {e}")
        # Positions on the worker's coins that it doesn't own: never touched, just reported (hourly).
        try:
            for p in self.ex.raw_positions():
                sym = p.get("symbol")
                if sym in self.cfg.symbols and sym not in mine:
                    key = f"foreign:{sym}"
                    if time.time() - self._last_error.get(key, 0) > 3600:
                        self._last_error[key] = time.time()
                        issues.append(f"{sym}: an open position not created by TTR is on Bitunix — "
                                      f"TTR skips {sym} entries while it's there")
        except Exception as e:
            issues.append(f"position list failed: {e}")
        if issues:
            self.notify(("🔎 Startup check:\n" if startup else "🔎 Reconcile:\n") + "\n".join(issues))
        else:
            log.info("Reconcile OK")

    # ---------- commands (called from Telegram handlers, in a thread) ----------

    def status_text(self) -> str:
        with self.lock:
            lines = ["📊 TTR status — LIVE" + (" | PAUSED (no new entries)" if self.paused else "")]
            try:
                acct = self.ex.account()
                lines.append(f"Account equity ${acct['equity']:,.2f} | available ${acct['available']:,.2f} | "
                             f"risk {self.cfg.risk_pct}% per trade")
            except Exception as e:
                lines.append(f"Account: could not read ({e})")
            tot = self.store.totals()
            if tot["trades"]:
                lines.append(f"Closed TTR trades {tot['trades']} | wins {tot['wins']} | P&L {_money(tot['pnl'])}")
            for sym in self.cfg.symbols:
                cs = self.candles.get(sym) or []
                trend = s.evaluate(cs, self.cfg)[-1].trend if cs else 0
                t = self.store.active_trade(sym)
                line = f"\n{sym}: {self._trend_name(trend)}"
                if not t:
                    lines.append(line + " | flat")
                    continue
                px = None
                try:
                    px = self.ex.last_price(sym)
                except Exception:
                    pass
                upnl = ((px - t["entry_price"]) * t["qty"] * t["direction"]
                        if px and t["entry_price"] and t["qty"] else None)
                r_txt = f" ({upnl / t['risk_amount']:+.2f}R)" if upnl is not None and t["risk_amount"] else ""
                lines.append(line + f" | {SIDE[t['direction']]} [{t['status']}] qty {t['qty']:g} {t['leverage']}x"
                             f"\n  Entry {self._px(sym, t['entry_price'])} | now {self._px(sym, px)} | "
                             f"SL {self._px(sym, t['stop'])} | uPnL {_money(upnl)}{r_txt}")
            return "\n".join(lines)

    def trades_text(self, n: int = 10) -> str:
        trades = self.store.closed_trades(limit=n)
        if not trades:
            return "No closed TTR trades yet."
        lines = [f"Last {len(trades)} closed TTR trades:"]
        for t in trades:
            lines.append(f"{_fmt_time(t['exit_time'])} {t['symbol']} {SIDE[t['direction']]} {t['exit_reason']} "
                         f"{self._px(t['symbol'], t['entry_price'])}→{self._px(t['symbol'], t['exit_price'])} "
                         f"{_money(t['pnl'])} ({(t['r_mult'] or 0):+.2f}R)")
        return "\n".join(lines)

    def set_paused(self, paused: bool) -> str:
        self.store.set("paused", paused)
        log.warning("TTR paused=%s", paused)
        return ("⏸️ TTR paused: no new entries. Open trades keep their SL, and trend flips still close them."
                if paused else "▶️ TTR resumed: the next trend flips will be traded.")

    def close_targets(self, arg: str) -> List[dict]:
        arg = arg.upper()
        if arg != "ALL" and not arg.endswith("USDT"):
            arg += "USDT"
        return [t for t in self.store.active_trades() if arg == "ALL" or t["symbol"] == arg]

    def close_trades(self, arg: str) -> str:
        """Close the worker's position(s) at market. It re-enters only on the coin's next trend flip."""
        with self.lock:
            out = []
            for t in self.close_targets(arg):
                sym = t["symbol"]
                try:
                    if t["status"] == "pending":
                        out.append(f"{sym}: entry still being placed — try again in a minute")
                    elif self.close_trade(t, "Manual close"):
                        out.append(f"{sym}: closed at market — P&L follows when Bitunix reports it. "
                                   f"TTR re-enters {sym} only on its next trend flip.")
                    else:
                        out.append(f"{sym}: close FAILED — the worker retries; check Bitunix")
                except Exception as e:
                    log.exception("close failed for %s", sym)
                    out.append(f"{sym}: close FAILED: {e} — check Bitunix")
            return "\n".join(out) or "No TTR positions to close."


def start(notify: Callable[[str], None]) -> Optional[TTRWorker]:
    """
    Called from main.py. Builds the worker and starts it in a daemon thread
    with its own restart loop, so a crash here never stops the existing bot.
    Returns None if TTR_ENABLED is false or the settings are invalid.
    """
    setup_logging()
    try:
        cfg = ttr_config.load()
    except Exception as e:
        log.error("Invalid TTR settings: %s", e)
        notify(f"[TTR] ⚠️ Not started — invalid settings in .env: {e}")
        return None
    if not cfg.enabled:
        log.info("TTR disabled (TTR_ENABLED is not true)")
        return None
    import config as bot_config
    if cfg.risk_pct > bot_config.MAX_RISK_PERCENT:
        msg = f"TTR_RISK_PCT {cfg.risk_pct} is above MAX_RISK_PERCENT {bot_config.MAX_RISK_PERCENT}"
        log.error(msg)
        notify(f"[TTR] ⚠️ Not started — {msg}.")
        return None
    from ttr.exchange import TTRExchange
    from ttr.market import MarketData
    worker = TTRWorker(cfg, Store(ttr_config.STATE_DB_PATH), notify, TTRExchange(), MarketData(), bot_config)
    stop = threading.Event()

    def supervise():
        backoff = 5
        while not stop.is_set():
            started = time.time()
            try:
                worker.run(stop)
            except BaseException as e:  # never let anything escape the thread
                log.exception("Worker crashed")
                worker.error("crash", f"Worker crashed: {e} — restarting in {backoff}s")
            if stop.is_set():
                break
            if time.time() - started > 600:
                backoff = 5
            stop.wait(backoff)
            backoff = min(backoff * 2, 300)

    threading.Thread(target=supervise, daemon=True, name="ttr-worker").start()
    log.info("TTR worker thread started")
    return worker
