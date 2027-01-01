"""Second live model: the 5-bar volatility squeeze, 1 contract. Signal and exits only; nodes._squeeze_entry places it.

OFF unless TRADING_SQUEEZE_LIVE=true. The signal is squeeze_preview.signal, so what trades is what the forward test logs.
Exits: +100%, breakeven after +25%, the -40% stop and the force close. It enters only when nothing is held (the pullback
model goes first), unless TRADING_SIDE_BY_SIDE gives it a position of its own. At most TRADING_SQUEEZE_MAX_TRADES (2) a day,
and no new entry after two squeeze losses.
With TRADING_WIN_TO_CONTINUE every trade after the first also needs the one before it to have won. Its trades are
separate from the pullback model's count and unlock rule.

EVIDENCE, THIN. Made live by the owner on 2026-12-23 before any real-quote trade had been logged.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timedelta

from . import pullback9, squeeze_preview

logger = logging.getLogger(__name__)

PLAYBOOK = "SQUEEZE:COIL5"
WIDTH, CONTRACTS, MAX_LOSSES = 2.0, 1, 2
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE_PATH = os.getenv("TRADING_SQUEEZE_LIVE_STATE_PATH", os.path.join(_ROOT, "squeeze_live_state.json"))


def enabled() -> bool:
    return os.getenv("TRADING_SQUEEZE_LIVE", "false").lower() == "true"


def is_squeeze_position(playbook: "str | None") -> bool:
    return (playbook or "").startswith("SQUEEZE")


def stop_pct() -> float:
    return -100.0 * squeeze_preview.STOP


def entry_extra(playbook: "str | None") -> float:
    """Dollars above the ask a squeeze entry may pay (TRADING_SQUEEZE_ENTRY_EXTRA), at most 0.10. 0 for other models."""
    if not is_squeeze_position(playbook):
        return 0.0
    try:
        return min(max(float(os.getenv("TRADING_SQUEEZE_ENTRY_EXTRA", "0")), 0.0), 0.10)
    except ValueError:
        return 0.0


def contracts() -> int:
    """Spreads per squeeze entry (TRADING_SQUEEZE_CONTRACTS, default 1). Anything unreadable or below 1 is 1."""
    try:
        return max(1, int(float(os.getenv("TRADING_SQUEEZE_CONTRACTS", str(CONTRACTS)))))
    except ValueError:
        return CONTRACTS


def ratchet_level(peak_pct: float) -> "float | None":
    """The return a ratcheted squeeze trade is sold at, or None while unarmed or off: once up
    TRADING_SQUEEZE_RATCHET_ARM_PCT, TRADING_SQUEEZE_RATCHET_GIVEBACK_PCT points below the best return seen."""
    try:
        arm = float(os.getenv("TRADING_SQUEEZE_RATCHET_ARM_PCT", "0"))
        back = float(os.getenv("TRADING_SQUEEZE_RATCHET_GIVEBACK_PCT", "20"))
    except ValueError:
        return None
    if arm <= 0 or back <= 0 or peak_pct < arm:
        return None
    return peak_pct - back


def exit_reason(playbook: "str | None", return_pct: float, peak_pct: "float | None") -> "str | None":
    """Target, ratchet or breakeven for a squeeze position. The percentage stop and force close are the engine's."""
    if not is_squeeze_position(playbook):
        return None
    if return_pct >= 100.0 * squeeze_preview.TARGET:
        return "SQUEEZE_TARGET"
    level = ratchet_level(max(peak_pct or 0.0, return_pct))
    if level is not None and return_pct <= level:
        return "SQUEEZE_RATCHET"
    if max(peak_pct or 0.0, return_pct) >= 100.0 * squeeze_preview.ARM and return_pct <= 0:
        return "SQUEEZE_BREAKEVEN"
    return None


def max_trades() -> int:
    """Squeeze entries allowed per day (TRADING_SQUEEZE_MAX_TRADES, default 2). 0 = no limit."""
    try:
        return max(0, int(float(os.getenv("TRADING_SQUEEZE_MAX_TRADES", "2"))))
    except ValueError:
        return 2


def _state(day: str) -> dict:
    try:
        with open(STATE_PATH, encoding="utf-8") as fh:
            st = json.load(fh)
        if st.get("day") == day:
            return st
    except (OSError, ValueError):
        pass
    return {"day": day}


def mark_tried(day: str, bar: str) -> None:
    """One order per signal bar, filled or not. Raises when it cannot be saved: no record, no order."""
    with open(STATE_PATH, "w", encoding="utf-8") as fh:
        json.dump({"day": day, "bar": bar}, fh)


def candidate(now: datetime, bars: "list | None" = None, closes: "list | None" = None) -> "dict | None":
    """A signal on the bar that just completed, or None. Raises on a data failure (the caller logs and skips)."""
    if not enabled() or now.weekday() >= 5 or not squeeze_preview.FIRST <= now.time() < squeeze_preview.FORCE:
        return None
    day = f"{now:%Y-%m-%d}"
    done = pullback9._closes(day, PLAYBOOK) if closes is None else closes
    if sum((r.get("realized_dollars") or 0) < 0 for r in done) >= MAX_LOSSES:
        return None
    cap = pullback9.chain_cap(
        done, max_trades(), free=pullback9.free_trades("TRADING_SQUEEZE_FREE_TRADES", 1)) if pullback9.win_to_continue() else max_trades()
    if cap > 0 and pullback9.trades_taken(day, PLAYBOOK) >= cap:
        return None
    bars = pullback9._bars(now) if bars is None else bars
    if not bars or not timedelta(0) <= now.replace(tzinfo=None) - squeeze_preview._end(bars[-1]) <= timedelta(minutes=4):
        return None
    call = squeeze_preview.signal(bars)
    if call is None or _state(day).get("bar") == bars[-1]["time"]:
        return None
    return {"call": call, "bar": bars[-1]["time"], "day": day}
