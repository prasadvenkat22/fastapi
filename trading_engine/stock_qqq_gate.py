"""The QQQ engine's entry rules, applied to single-stock 0DTE spreads.

Same logic as trading_engine/nodes.py, read per name:
  * EMA9 / SMA20 regime on the stock's own 1-minute bars (calls need the regime up, puts down)
  * ADDQ (market-wide breadth, the readings the QQQ engine records every minute):
    entry minimum, and direction over a window
  * chasing filter: no call in the top X% of the stock's day range, no put in the bottom X%
  * no new puts after the put cutoff (ET)

Parameters come from the same TRADING_BAND_TOUCH_* settings, so one set of UI values drives both.
TRADING_DTE0_QQQ_GATE = true (veto, default) | false (off) | record (env only: log, refuse nothing).
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)
NY = ZoneInfo("America/New_York")


def _f(name: str, default: str) -> float:
    return float(os.getenv(name, default) or default)


def mode() -> str:
    m = os.getenv("TRADING_DTE0_QQQ_GATE", "true").strip().lower()
    return "off" if m in ("false", "0", "off", "no") else ("record" if m == "record" else "veto")


def regime(close) -> "str | None":
    """'CALL', 'PUT' or None: the QQQ engine's EMA9/SMA20 regime on a close series."""
    p = int(_f("TRADING_BAND_TOUCH_PERIOD", "20"))
    nb = int(_f("TRADING_BAND_TOUCH_EMA_BARS", "5"))
    sb = int(_f("TRADING_BAND_TOUCH_SMA_SLOPE_BARS", "0")) or nb
    m, gap_min = _f("TRADING_BAND_TOUCH_EMA_MIN", "0"), _f("TRADING_BAND_TOUCH_EMA_GAP", "0")
    if len(close) < p + nb + 2 or len(close) < p + sb + 1:
        return None
    e = close.ewm(span=9, adjust=False).mean()
    s_now = float(e.iloc[-1] - e.iloc[-1 - nb])
    mid = float(close.iloc[-p:].mean())
    sma_then = float(close.iloc[-p - sb:-sb].mean())
    sma_prev = float(close.iloc[-p - 1:-1].mean())
    gap, gap_prev = float(e.iloc[-1]) - mid, float(e.iloc[-2]) - sma_prev
    if gap >= gap_min and gap > gap_prev and s_now > m and mid - sma_then > 0:
        return "CALL"
    if -gap >= gap_min and gap < gap_prev and s_now < -m and mid - sma_then < 0:
        return "PUT"
    return None


def addq_refusal(bullish: bool, r: "float | None", ago: "float | None") -> "str | None":
    """ADDQ entry minimum and direction, same rules as nodes.addq_refusal."""
    if r is None:
        return None
    window = _f("TRADING_BAND_TOUCH_ADDQ_SLOPE_MINUTES", "0")
    if window > 0:
        if ago is None:
            return f"ADDQ direction unknown: under {window:g} min of readings"
        d, mv = r - ago, _f("TRADING_BAND_TOUCH_ADDQ_SLOPE_MIN", "0.01")
        if bullish and d <= mv:
            return f"ADDQ {d:+.2f} over {window:g} min is not rising"
        if not bullish and d >= -mv:
            return f"ADDQ {d:+.2f} over {window:g} min is not falling"
    mn = _f("TRADING_BAND_TOUCH_ADDQ_ENTRY_MIN", "0")
    if mn > 0:
        if bullish and r < mn:
            return f"ADDQ {r:+.2f} is under +{mn:g}"
        if not bullish and r > -mn:
            return f"ADDQ {r:+.2f} is over -{mn:g}"
    lvl = _f("TRADING_BAND_TOUCH_ADDQ_LEVEL", "0")
    if lvl > 0:
        if bullish and r < -lvl:
            return f"ADDQ {r:+.2f} is below -{lvl:g}"
        if not bullish and r > lvl:
            return f"ADDQ {r:+.2f} is above +{lvl:g}"
    return None


def extreme_refusal(bullish: bool, spot: float, day_hi: float, day_lo: float,
                    r: "float | None" = None) -> "str | None":
    pct = _f("TRADING_BAND_TOUCH_EXTREME_PCT", "0")
    ex = _f("TRADING_BAND_TOUCH_EXTREME_ADDQ_EXEMPT", "0")
    if ex > 0 and r is not None and ((bullish and r >= ex) or (not bullish and r <= -ex)):
        return None                                    # strong breadth: a trend keeps making new extremes
    rng = day_hi - day_lo
    if pct <= 0 or rng <= 0 or rng < spot * 0.003:     # ~0.3% of price: no range worth reading yet
        return None
    pos = (spot - day_lo) / rng * 100.0
    if bullish and pos >= 100.0 - pct:
        return f"at {pos:.0f}% of the day's range, chasing the high"
    if not bullish and pos <= pct:
        return f"at {pos:.0f}% of the day's range, chasing the low"
    return None


def put_cutoff_refusal(bullish: bool, now: "datetime | None" = None) -> "str | None":
    if bullish:
        return None
    end = os.getenv("TRADING_BAND_TOUCH_PUT_END", "16:00").strip()
    try:
        h, m = (int(x) for x in end.split(":"))
        now = now or datetime.now(NY)
        if (now.hour, now.minute) > (h, m):
            return f"no new put spreads after {end} ET"
    except Exception:
        return None
    return None


def breadth_readings() -> "tuple[float | None, float | None]":
    """(latest net ratio, ratio ~ADDQ_SLOPE_MINUTES ago) from the QQQ engine's recorded readings."""
    try:
        from config.db_pgrs import SessionLocal
        from models_pgdb.trading_models import BreadthReading
        window = _f("TRADING_BAND_TOUCH_ADDQ_SLOPE_MINUTES", "0")
        partial = _f("TRADING_BAND_TOUCH_ADDQ_PARTIAL_MIN", "0")
        today = datetime.now(NY).replace(hour=0, minute=0, second=0, microsecond=0)
        db = SessionLocal()
        try:
            rows = (db.query(BreadthReading.net_ratio, BreadthReading.recorded_at)
                    .filter(BreadthReading.recorded_at >= today)
                    .order_by(BreadthReading.recorded_at).all())
        finally:
            db.close()
        if not rows:
            return None, None
        r, ts = rows[-1]
        ago = None
        if window > 0:
            older = [x for x, t in rows if t <= ts - timedelta(minutes=window)]
            if older:
                ago = older[-1]
            elif partial > 0 and (ts - rows[0][1]).total_seconds() / 60.0 >= partial:
                ago = rows[0][0]
        return float(r), (None if ago is None else float(ago))
    except Exception:
        logger.warning("ADDQ readings unavailable.", exc_info=True)
        return None, None


_BARS: dict = {}


def _stock_bars(sym: str):
    if sym not in _BARS:
        import yfinance as yf
        pre = os.getenv("TRADING_BAND_TOUCH_PREMARKET", "false").lower() == "true"
        try:
            _BARS[sym] = yf.Ticker(sym).history(period="1d", interval="1m", prepost=pre)
        except Exception:
            logger.warning("%s 1-minute bars unavailable.", sym, exc_info=True)
            _BARS[sym] = None
    return _BARS[sym]


def gate(sym: str, bullish: bool, now: "datetime | None" = None) -> "tuple[bool, str]":
    """(ok, why) for a stock structure. Anything unreadable refuses: no data, no entry."""
    why = put_cutoff_refusal(bullish, now)
    if why:
        return False, why
    bars = _stock_bars(sym)
    if bars is None or bars.empty:
        return False, "no 1-minute bars"
    close = bars["Close"].astype(float)
    sig = regime(close)
    want = "CALL" if bullish else "PUT"
    if sig != want:
        return False, f"EMA9/SMA20 regime is {sig or 'flat'}, needs {want}"
    spot = float(close.iloc[-1])
    if not bullish:
        n_min = int(_f("TRADING_BAND_TOUCH_PUT_TREND_MINUTES", "0"))
        if n_min > 0 and (len(close) <= n_min or spot >= float(close.iloc[-1 - n_min])):
            return False, f"not below its price {n_min} min ago (no downtrend)"
        p = int(_f("TRADING_BAND_TOUCH_PERIOD", "20"))
        if os.getenv("TRADING_BAND_TOUCH_PUT_BELOW_SMA", "false").lower() == "true" and spot >= float(close.iloc[-p:].mean()):
            return False, "not below its 20-SMA"
    r, ago = breadth_readings()
    try:
        reg = bars[bars.index.tz_convert(NY).time >= datetime(2000, 1, 1, 9, 30).time()]
        hi, lo = max(float(reg["High"].max()), spot), min(float(reg["Low"].min()), spot)
        why = extreme_refusal(bullish, spot, hi, lo, r)
        if why:
            return False, why
    except Exception:
        return False, "day range unreadable"
    why = addq_refusal(bullish, r, ago)
    if why:
        return False, why
    return True, f"regime {sig}, ADDQ {'?' if r is None else format(r, '+.2f')}"
