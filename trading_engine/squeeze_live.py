"""Second live model: the 5-bar volatility squeeze, 1 contract. Signal and exits only; nodes._squeeze_entry places it.

OFF unless TRADING_SQUEEZE_LIVE=true. The signal is squeeze_preview.signal, so what trades is what the forward test logs.
Exits: +100%, breakeven after +25%, the -40% stop and the force close. One position in the engine at a time, so it enters
only when nothing is held (the pullback model goes first). At most TRADING_SQUEEZE_MAX_TRADES (2) a day,
and no new entry after two squeeze losses. Its trades are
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


def exit_reason(playbook: "str | None", return_pct: float, peak_pct: "float | None") -> "str | None":
    """Target or breakeven for a squeeze position. The percentage stop and force close are the engine's."""
    if not is_squeeze_position(playbook):
        return None
    if return_pct >= 100.0 * squeeze_preview.TARGET:
        return "SQUEEZE_TARGET"
    if max(peak_pct or 0.0, return_pct) >= 100.0 * squeeze_preview.ARM and return_pct <= 0:
        return "SQUEEZE_BREAKEVEN"
    return None


def max_trades() -> int:
    """Squeeze entries allowed per day (TRADING_SQUEEZE_MAX_TRADES, default 2). 0 = no limit."""
    try:
        return max(0, int(float(os.getenv("TRADING_SQUEEZE_MAX_TRADES", "2"))))
    except ValueError:
        return 2


def trades_taken(day: str) -> int:
    """Squeeze trades already done on `day`, from the trade journal. An entry that never filled does not count: it
    wrote no filled open and has no close."""
    from .position_recorder import TRADES_PATH
    opens = closes = 0
    try:
        with open(TRADES_PATH, encoding="utf-8") as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if r.get("playbook") != PLAYBOOK or str(r.get("t", ""))[:10] != day:
                    continue
                opens += r.get("kind") == "open" and bool(r.get("filled"))
                closes += r.get("kind") == "close" and not r.get("rejected")
    except OSError:
        return 0
    return max(opens, closes)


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
    if 0 < max_trades() <= trades_taken(day):
        return None
    bars = pullback9._bars(now) if bars is None else bars
    if not bars or not timedelta(0) <= now.replace(tzinfo=None) - squeeze_preview._end(bars[-1]) <= timedelta(minutes=4):
        return None
    call = squeeze_preview.signal(bars)
    if call is None or _state(day).get("bar") == bars[-1]["time"]:
        return None
    return {"call": call, "bar": bars[-1]["time"], "day": day}
