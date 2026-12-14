"""Live PDHL: the prior-day high/low breakout the preview scores, traded for real. 1 contract, 5-minute signal, underlying stop.

OFF BY DEFAULT (TRADING_PDHL_LIVE=false). It reuses pdhl_preview's signal, so what trades is exactly what the forward
scorecard measures. Evidence is thin and in-sample: PDHL was the best of ~84 rule/exit combinations on 60 sessions of
QQQ bars (stop only, hold to the close: +$33/day, t +2.9, 39 trades) priced with a formula that ran about $10 a trade too
generous against live fills once. The real-quote forward test had ONE session when this was written. Going live is the
owner's call (2026-12-13), ahead of the pre-committed 30-session rule; the guards below limit what that can cost.

GUARDS. 1 contract; one attempt a day; only a signal of the same session no older than 10 minutes, with the underlying
within 0.10 ATR of the signal bar's close; only until 14:00 ET; the spread's ask debit at or under
TRADING_PDHL_LIVE_MAX_DEBIT; the engine's buying-power cap must leave 1 contract; the daily-loss halt applies; it never
opens while any engine position is open. EXITS (nodes.execution_risk_agent): force close, the underlying stop 0.20 x ATR10
from the signal close (checked every cycle on the 1-minute spot, tighter than the replay's 5-minute closes), and a wide
percentage backstop for a dead data feed. No take profit, profit lock or EMA9 cut: winners run to the force close, which is
15:30 ET, not the replay's 15:45.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, time as dtime

logger = logging.getLogger(__name__)

ENABLED = os.getenv("TRADING_PDHL_LIVE", "false").lower() == "true"
STOP_ATR = 0.20
MAX_DRIFT_ATR = 0.10
MAX_AGE_SECONDS = 600
LAST_ENTRY = dtime(14, 0)
PLAYBOOK = "PDHL:BREAKOUT"
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIVE_STATE_PATH = os.getenv("TRADING_PDHL_LIVE_STATE_PATH", os.path.join(_ROOT, "pdhl_live_state.json"))


def _env_float(key: str, default: float) -> float:
    try:
        return float(os.getenv(key, str(default)))
    except ValueError:
        return default


def width() -> float:
    w = _env_float("TRADING_PDHL_LIVE_WIDTH", 2.0)
    return w if 1.0 <= w <= 5.0 else 2.0


def max_debit() -> float:
    return _env_float("TRADING_PDHL_LIVE_MAX_DEBIT", 1.50)


def backstop_pct() -> float:
    return _env_float("TRADING_PDHL_LIVE_BACKSTOP_PCT", -60.0)


def is_pdhl_position(playbook: "str | None") -> bool:
    return (playbook or "").startswith("PDHL")


def _read(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def load_state(day: str) -> dict:
    st = _read(LIVE_STATE_PATH)
    return st if st.get("day") == day else {"day": day}


def save_state(st: dict) -> None:
    try:
        with open(LIVE_STATE_PATH, "w", encoding="utf-8") as fh:
            json.dump(st, fh)
    except OSError:
        logger.exception("Could not save the PDHL live state; the stop level for the open position is at risk.")


def stop_level(call: bool, spot: float, atr10: float) -> float:
    """Underlying stop: 0.20 x ATR10 against the signal close."""
    return spot - STOP_ATR * atr10 if call else spot + STOP_ATR * atr10


def candidate(now: datetime, enabled: "bool | None" = None, preview_state: "dict | None" = None,
              live_state: "dict | None" = None, now_ts: "float | None" = None) -> "dict | None":
    """Today's tradable PDHL signal, or None. Pure given its inputs (they default to the files on disk)."""
    if not (ENABLED if enabled is None else enabled):
        return None
    if now.time() >= LAST_ENTRY:
        return None
    day = now.strftime("%Y-%m-%d")
    live = live_state if live_state is not None else load_state(day)
    if live.get("attempted"):
        return None
    if preview_state is None:
        from . import pdhl_preview
        preview_state = pdhl_preview._load_state(day)
    sig = preview_state.get("signal")
    if preview_state.get("day") != day or not sig or not sig.get("atr10") or not sig.get("at"):
        return None
    if (now_ts if now_ts is not None else now.timestamp()) - float(sig["at"]) > MAX_AGE_SECONDS:
        return None                                   # a stale signal is not chased
    call, spot, atr = bool(sig["call"]), float(sig["spot"]), float(sig["atr10"])
    return {"call": call, "stop": stop_level(call, spot, atr), "entry_spot": spot, "atr10": atr, "bar": sig["bar"], "day": day}


def stop_hit(call: bool, spot: float, stop: float) -> bool:
    return spot <= stop if call else spot >= stop
