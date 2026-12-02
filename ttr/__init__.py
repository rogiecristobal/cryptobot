"""
Trend Target Ribbon (short name "ttr"): a background 4H strategy worker.

A port of the "TTR Portfolio Backtest" Pine script with its default settings:
exit on an opposite trend flip, fixed stop, longs and shorts. It runs inside
the existing bot's process (started from main.py), trades the coins in
TTR_SYMBOLS on Bitunix futures, sizes every trade at TTR_RISK_PCT of the whole
account's equity, and never touches positions or orders it did not create.

Modules:
  config.py        TTR_* settings from .env
  strategy.py      pure strategy maths (no network): Pine indicators, trend
                   flips, stop and sizing, and a Pine-exact portfolio backtest
  market.py        public Bitunix 4h candles
  store.py         the worker's own SQLite state (data/ttr_state.db)
  exchange.py      the worker's private Bitunix calls
  worker.py        the background loop: candles, flips, entries, exits, SL checks
  telegram_cmds.py /ttr_* commands, registered on the existing Telegram bot
  replay.py        python -m ttr.replay --from 2026-11-01
"""
