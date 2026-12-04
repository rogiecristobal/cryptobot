"""
TTR settings, read from TTR_* keys in .env.

The defaults are the Pine script's defaults. This module does not import the
bot's own config.py, so the replay command and the tests run without API keys.
"""
import os
from dataclasses import dataclass, field

from dotenv import load_dotenv

load_dotenv()

BOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(BOT_DIR, "data")
LOG_DIR = os.path.join(BOT_DIR, "logs")
STATE_DB_PATH = os.path.join(DATA_DIR, "ttr_state.db")
LOG_PATH = os.path.join(LOG_DIR, "ttr.log")

DEFAULT_SYMBOLS = "EVAAUSDT,ZECUSDT,PIEVERSEUSDT,1000PEPEUSDT"


def _str(name: str, default: str) -> str:
    raw = os.getenv(name)
    return raw.strip() if raw and raw.strip() else default


def _bool(name: str, default: bool) -> bool:
    raw = _str(name, "")
    if not raw:
        return default
    if raw.lower() in ("1", "true", "yes", "on"):
        return True
    if raw.lower() in ("0", "false", "no", "off"):
        return False
    raise RuntimeError(f"{name} must be true or false, got {raw!r}")


def _float(name: str, default: float) -> float:
    raw = _str(name, str(default))
    try:
        return float(raw)
    except ValueError:
        raise RuntimeError(f"{name} must be a number, got {raw!r}")


def _int(name: str, default: int) -> int:
    raw = _str(name, str(default))
    try:
        return int(raw)
    except ValueError:
        raise RuntimeError(f"{name} must be a whole number, got {raw!r}")


def parse_symbols(raw: str) -> list:
    out = []
    for part in raw.split(","):
        sym = part.strip().upper().replace("/", "")
        if not sym:
            continue
        if not sym.endswith("USDT"):
            sym += "USDT"
        if sym not in out:
            out.append(sym)
    return out


def _check(ok: bool, msg: str):
    if not ok:
        raise RuntimeError(msg)


@dataclass
class TTRConfig:
    enabled: bool = False
    symbols: list = field(default_factory=lambda: parse_symbols(DEFAULT_SYMBOLS))
    risk_pct: float = 3.0
    allow_long: bool = True
    allow_short: bool = True
    # Trend
    alma_length: int = 34
    alma_offset: float = 0.85
    alma_sigma: float = 6.0
    dev_length: int = 34
    dev_mult: float = 0.65
    slope_length: int = 3
    slope_min: float = 0.08
    # Bot-only, opt-in: a flip with |slope| below this is FLAT -> no entry (the flip still closes a trade). 0 = off
    flat_slope: float = 0.0
    atr_length: int = 14
    # Stop
    stop_lookback: int = 12
    min_stop_atr: float = 0.75
    max_stop_atr: float = 3.0
    # Costs (used to size the position so a full stop-out loses about risk_pct)
    taker_fee_pct: float = 0.06
    slippage_pct: float = 0.05
    stop_slippage_pct: float = 0.05
    size_for_costs: bool = True
    # Live only: skip an entry this long after its candle closed (the exit still happens)
    late_entry_minutes: int = 15

    def validate(self):
        # Same limits as the Pine script's inputs.
        _check(bool(self.symbols), "TTR_SYMBOLS is empty")
        _check(0.05 <= self.risk_pct <= 10, f"TTR_RISK_PCT must be 0.05-10, got {self.risk_pct}")
        _check(self.allow_long or self.allow_short, "TTR_ALLOW_LONG and TTR_ALLOW_SHORT can't both be false")
        _check(self.alma_length >= 5, f"TTR_ALMA_LENGTH must be at least 5, got {self.alma_length}")
        _check(0 <= self.alma_offset <= 1, f"TTR_ALMA_OFFSET must be 0-1, got {self.alma_offset}")
        _check(1 <= self.alma_sigma <= 15, f"TTR_ALMA_SIGMA must be 1-15, got {self.alma_sigma}")
        _check(self.dev_length >= 5, f"TTR_DEV_LENGTH must be at least 5, got {self.dev_length}")
        _check(0.1 <= self.dev_mult <= 3, f"TTR_DEV_MULT must be 0.1-3, got {self.dev_mult}")
        _check(1 <= self.slope_length <= 10, f"TTR_SLOPE_LENGTH must be 1-10, got {self.slope_length}")
        _check(0 <= self.slope_min <= 1, f"TTR_SLOPE_MIN must be 0-1, got {self.slope_min}")
        _check(self.flat_slope == 0 or self.slope_min <= self.flat_slope <= 2,
               f"TTR_FLAT_SLOPE must be 0 (off) or between TTR_SLOPE_MIN ({self.slope_min}) and 2, "
               f"got {self.flat_slope}")
        _check(self.atr_length >= 5, f"TTR_ATR_LENGTH must be at least 5, got {self.atr_length}")
        _check(3 <= self.stop_lookback <= 50, f"TTR_STOP_LOOKBACK must be 3-50, got {self.stop_lookback}")
        _check(0.25 <= self.min_stop_atr <= 3, f"TTR_MIN_STOP_ATR must be 0.25-3, got {self.min_stop_atr}")
        _check(1 <= self.max_stop_atr <= 8, f"TTR_MAX_STOP_ATR must be 1-8, got {self.max_stop_atr}")
        _check(self.min_stop_atr <= self.max_stop_atr, "TTR_MIN_STOP_ATR can't be above TTR_MAX_STOP_ATR")
        _check(0 <= self.taker_fee_pct <= 1, f"TTR_TAKER_FEE_PCT must be 0-1, got {self.taker_fee_pct}")
        _check(0 <= self.slippage_pct <= 2, f"TTR_SLIPPAGE_PCT must be 0-2, got {self.slippage_pct}")
        _check(0 <= self.stop_slippage_pct <= 2, f"TTR_STOP_SLIPPAGE_PCT must be 0-2, got {self.stop_slippage_pct}")
        _check(self.late_entry_minutes >= 1, f"TTR_LATE_ENTRY_MINUTES must be at least 1, got {self.late_entry_minutes}")
        return self

    def warmup_candles(self) -> int:
        """Candles before the indicators are all defined."""
        return max(self.alma_length + self.slope_length, self.dev_length, self.atr_length, self.stop_lookback + 1)

    def summary(self) -> str:
        sides = "long+short" if self.allow_long and self.allow_short else ("long only" if self.allow_long else "short only")
        return (f"coins {','.join(self.symbols)} 4H | risk {self.risk_pct}% of account equity | {sides} | "
                f"ALMA {self.alma_length}/{self.alma_offset}/{self.alma_sigma} dev {self.dev_length}x{self.dev_mult} "
                f"slope {self.slope_length}>{self.slope_min} ATR {self.atr_length} | "
                f"{f'no entry if FLAT (|slope| < {self.flat_slope})' if self.flat_slope > 0 else 'FLAT filter off'} | stop lookback "
                f"{self.stop_lookback}, {self.min_stop_atr}-{self.max_stop_atr} ATR, fixed | exit on trend flip | "
                f"costs taker {self.taker_fee_pct}% slip {self.slippage_pct}% (+{self.stop_slippage_pct}% stops)"
                f"{' sized in' if self.size_for_costs else ''} | late after {self.late_entry_minutes} min")


def load() -> TTRConfig:
    return TTRConfig(
        enabled=_bool("TTR_ENABLED", False),
        symbols=parse_symbols(_str("TTR_SYMBOLS", DEFAULT_SYMBOLS)),
        risk_pct=_float("TTR_RISK_PCT", 3.0),
        allow_long=_bool("TTR_ALLOW_LONG", True),
        allow_short=_bool("TTR_ALLOW_SHORT", True),
        alma_length=_int("TTR_ALMA_LENGTH", 34),
        alma_offset=_float("TTR_ALMA_OFFSET", 0.85),
        alma_sigma=_float("TTR_ALMA_SIGMA", 6.0),
        dev_length=_int("TTR_DEV_LENGTH", 34),
        dev_mult=_float("TTR_DEV_MULT", 0.65),
        slope_length=_int("TTR_SLOPE_LENGTH", 3),
        slope_min=_float("TTR_SLOPE_MIN", 0.08),
        flat_slope=_float("TTR_FLAT_SLOPE", 0.0),
        atr_length=_int("TTR_ATR_LENGTH", 14),
        stop_lookback=_int("TTR_STOP_LOOKBACK", 12),
        min_stop_atr=_float("TTR_MIN_STOP_ATR", 0.75),
        max_stop_atr=_float("TTR_MAX_STOP_ATR", 3.0),
        taker_fee_pct=_float("TTR_TAKER_FEE_PCT", 0.06),
        slippage_pct=_float("TTR_SLIPPAGE_PCT", 0.05),
        stop_slippage_pct=_float("TTR_STOP_SLIPPAGE_PCT", 0.05),
        size_for_costs=_bool("TTR_SIZE_FOR_COSTS", True),
        late_entry_minutes=_int("TTR_LATE_ENTRY_MINUTES", 15),
    ).validate()
