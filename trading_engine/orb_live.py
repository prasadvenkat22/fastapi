"""Live ORB candidate D: the opening-range breakout the preview scores, traded for real, 1 contract, width 4.

OFF BY DEFAULT (TRADING_ORB_LIVE=false). It reuses orb_preview's signal, so what trades is exactly what the forward
scorecard measures (column D: filter B, width-4 spread, structural stop, 9-EMA cut exit). Evidence is thin: a 60-session
formula-priced backtest in which the baseline's inverse earned as much (no proven direction edge) and a 144-config search
whose train/test rank correlation was -0.03. Going live is the owner's call, made 2026-12-11 against the pre-committed
30-session rule; the guards below limit what that can cost.

GUARDS. 1 contract; one attempt a day; only on a filter-B signal; only until 11:00 ET; the spread's ask debit must be at
or under TRADING_ORB_LIVE_MAX_DEBIT; the engine's buying-power cap must leave 1 contract; the daily-loss halt applies; it
never opens while any engine position is open. Exits (nodes.execution_risk_agent): force close, the structural stop (the
underlying trades through the far side of the opening range), a 1-minute close beyond the 9-EMA at any return, and a wide
percentage backstop for a dead data feed. One contract cannot scale out, so the backtest's half-off at 1.5R is NOT
traded and the take profit and profit lock are skipped for these positions: winners run to the EMA9 cut.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, time as dtime

from . import orb_preview, pullback9

logger = logging.getLogger(__name__)

ENABLED = os.getenv("TRADING_ORB_LIVE", "false").lower() == "true"
WIDTH_DEFAULT = 2.0


def width() -> float:
    """Spread width in dollars (TRADING_ORB_LIVE_WIDTH). 4 is the pre-registered candidate D; 2 is the baseline."""
    try:
        w = float(os.getenv("TRADING_ORB_LIVE_WIDTH", str(WIDTH_DEFAULT)))
    except ValueError:
        return WIDTH_DEFAULT
    return w if 1.0 <= w <= 5.0 else WIDTH_DEFAULT


LAST_ENTRY = orb_preview._env_time("TRADING_ORB_LIVE_LAST_ENTRY", "11:00")
PLAYBOOK = "ORB_D:BREAKOUT"
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIVE_STATE_PATH = os.getenv("TRADING_ORB_LIVE_STATE_PATH", os.path.join(_ROOT, "orb_live_state.json"))


def filter_b_on() -> bool:
    """Filter B (prior day's range under its 10-day ATR) gates live entries unless TRADING_ORB_FILTER_B=false."""
    return os.getenv("TRADING_ORB_FILTER_B", "true").lower() == "true"


def trend_filter_on() -> bool:
    """TRADING_ORB_TREND_FILTER=true: trade only WITH the daily trend. A call needs the prior close above its 10-day average
    close, a put needs it at or below. 60-session replay: with-trend +$23/trade, against-trend +$2/trade."""
    return os.getenv("TRADING_ORB_TREND_FILTER", "false").lower() == "true"


def ema9_cut_on() -> bool:
    """The 1-minute-close-beyond-9-EMA exit for a live ORB position. TRADING_ORB_EMA9_CUT=false holds to the structural
    stop, the wide backstop and the 15:45 force close."""
    return os.getenv("TRADING_ORB_EMA9_CUT", "true").lower() == "true"


def max_debit() -> float:
    try:
        return float(os.getenv("TRADING_ORB_LIVE_MAX_DEBIT", "2.50"))
    except ValueError:
        return 2.50


def backstop_pct() -> float:
    try:
        return float(os.getenv("TRADING_ORB_LIVE_BACKSTOP_PCT", "-60"))
    except ValueError:
        return -60.0


def _setting(name: str) -> float:
    try:
        return float(os.getenv(name, "0"))
    except ValueError:
        return 0.0


def note_exit(playbook: "str | None", return_pct: float, peak_pct: "float | None", now: datetime,
              live_state: "dict | None" = None, preview_state: "dict | None" = None,
              bars: "list | None" = None) -> "str | None":
    """The pasted-note exits for an ORB position (not the pullback model), each off at 0 / false:
    take profit, breakeven, time stop (never reached the breakeven gain in time) and a 5-minute close back past the
    opening range's midpoint. The percentage stop is the backstop setting."""
    if not (playbook or "").startswith("ORB_D"):
        return None
    peak = max(peak_pct or 0.0, return_pct)
    target, arm = _setting("TRADING_ORB_TAKE_PROFIT_PCT"), _setting("TRADING_ORB_BREAKEVEN_ARM_PCT")
    limit = _setting("TRADING_ORB_TIME_STOP_MIN")
    if target > 0 and return_pct >= target:
        return "ORB_TAKE_PROFIT"
    if arm > 0 and peak >= arm and return_pct <= 0:
        return "ORB_BREAKEVEN"
    day = now.strftime("%Y-%m-%d")
    live = live_state if live_state is not None else load_state(day)
    if limit > 0 and arm > 0 and peak < arm and live.get("opened"):
        if (now - datetime.fromisoformat(live["opened"])).total_seconds() >= limit * 60:
            return "ORB_TIME_STOP"
    if os.getenv("TRADING_ORB_MIDPOINT_STOP", "false").lower() != "true":
        return None
    try:
        pv = preview_state if preview_state is not None else orb_preview._load_state(day)
        done = bars if bars is not None else orb_preview._bars_today(now)
        mid = (float(pv["orh"]) + float(pv["orl"])) / 2
        last = done[-1]
        if last["time"] > live["bar"] and (last["close"] < mid if live["call"] else last["close"] > mid):
            return "ORB_MIDPOINT"
    except Exception:
        logger.exception("ORB midpoint stop could not be checked this cycle.")
    return None


def is_orb_position(playbook: "str | None") -> bool:
    return (playbook or "").startswith(("ORB_D", "PULLBACK9", "SQUEEZE"))   # all use the solo exit path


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
        logger.exception("Could not save the ORB live state; the stop level for the open position is at risk.")


def candidate(now: datetime, enabled: "bool | None" = None, preview_state: "dict | None" = None,
              live_state: "dict | None" = None) -> "dict | None":
    """Today's tradable signal, or None: the 9-EMA pullback model when it is on (it replaces ORB and none of the ORB
    filters apply), otherwise the ORB signal."""
    if pullback9.enabled():
        day = now.strftime("%Y-%m-%d")
        st = live_state if live_state is not None else load_state(day)
        cap = pullback9.daily_cap(day)
        taken = st.get("count", 0)                      # order attempts
        if pullback9.win_to_continue():                 # here an unfilled try must not use up the trade
            if taken >= 3 * max(pullback9.max_trades(), 1):
                return None                             # backstop if the journal stops being written
            taken = pullback9.trades_taken(day)
        if cap > 0 and taken >= cap:
            return None
        sig = pullback9.candidate(now, LAST_ENTRY, after=st.get("bar"))
        return None if sig is None else dict(sig, playbook=pullback9.PLAYBOOK)
    if not (ENABLED if enabled is None else enabled):
        return None
    if now.time() >= LAST_ENTRY:
        return None
    day = now.strftime("%Y-%m-%d")
    live = live_state if live_state is not None else load_state(day)
    if live.get("attempted"):
        return None
    if preview_state is None:
        from . import orb_preview
        preview_state = orb_preview._load_state(day)
    sig, ctx = preview_state.get("signal"), preview_state.get("ctx")
    if preview_state.get("day") != day or not sig or not ctx:
        return None
    if filter_b_on() and not (ctx.get("prior_range") is not None and ctx.get("atr10") and ctx["prior_range"] < ctx["atr10"]):
        return None                                   # filter B: the prior day's range under its 10-day ATR
    if trend_filter_on():
        pc, sma = ctx.get("prior_close"), ctx.get("sma10_close")
        if pc is None or sma is None:
            return None                               # no daily trend known: fail closed rather than guess a direction
        if bool(sig["call"]) != (float(pc) > float(sma)):
            return None                               # against the daily trend
    return {"call": bool(sig["call"]), "stop": float(sig["stop"]), "entry_spot": float(sig["entry_spot"]),
            "bar": sig["bar"], "day": day}


def structural_stop_hit(call: bool, spot: float, stop: float) -> bool:
    return spot <= stop if call else spot >= stop
