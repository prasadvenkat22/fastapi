"""Live 9-EMA pullback model (replaces ORB when TRADING_PULLBACK9_LIVE=true). Signal only; nodes._orb_entry places it.

RULES, on completed 5-minute QQQ bars (mirrored for a put):
  bias     close above the session VWAP, and the 20 SMA higher than 3 bars ago
  pullback a bar's low touches the 9 EMA while staying above VWAP (losing the bias or VWAP starts over)
  trigger  a close back above the 9 EMA, with the 9 EMA above the 20 SMA, from 10:00 on
Each fresh pullback is a new signal, calls and puts, one position at a time. No ADDQ / breadth filter. 9 EMA and 20 SMA run continuously across sessions.

EVIDENCE, THIN. 60-session replay on modelled prices (2026-12-22), 20% stop, entries to 15:30: 59 trades, +$13.43 a day,
about 1 in 4 win. It was the best of 24 versions on one sample. Going live is the owner's call.
Exits: the TRADING_PULLBACK9_TAKE_PROFIT_PCT target, the TRADING_ORB_LIVE_BACKSTOP_PCT stop and the force close. No structural stop, no EMA cut.
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, time as dtime, timedelta

logger = logging.getLogger(__name__)

PLAYBOOK = "PULLBACK9:VWAP_SMA"
EARLIEST = dtime(10, 0)          # no signal from a bar that closes before this
FRESH = timedelta(minutes=10)    # a signal older than this is missed, never chased


def enabled() -> bool:
    return os.getenv("TRADING_PULLBACK9_LIVE", "false").lower() == "true"


def _t(bar: dict) -> datetime:
    return datetime.strptime(bar["time"][:19].replace("T", " "), "%Y-%m-%d %H:%M:%S")


def signals(bars: list, day: str, last_entry: dtime):
    """Every signal of the day, oldest first. `bars`: completed 5-minute bars, oldest first, with earlier sessions for warm-up."""
    closes, ema, sma = [], [], []
    for b in bars:
        c = b["close"]
        closes.append(c)
        ema.append(c if not ema else ema[-1] + 0.2 * (c - ema[-1]))
        sma.append(sum(closes[-20:]) / 20.0 if len(closes) >= 20 else None)
    today = [i for i, b in enumerate(bars) if b["time"][:10] == day]
    pv = vol = 0.0
    armed = {True: False, False: False}
    for n, i in enumerate(today):
        b = bars[i]
        pv += (b["high"] + b["low"] + b["close"]) / 3.0 * b["volume"]
        vol += b["volume"]
        if n < 3 or vol <= 0 or sma[today[n - 3]] is None:
            continue
        closed = _t(b) + timedelta(minutes=5)
        if closed.time() > last_entry:
            break
        vwap, c = pv / vol, b["close"]
        for up, s in ((True, 1), (False, -1)):
            pull = b["low"] if up else b["high"]
            if not (s * (c - vwap) > 0 and s * (sma[i] - sma[today[n - 3]]) > 0) or s * (pull - vwap) <= 0:
                armed[up] = False
                continue
            if s * (pull - ema[i]) <= 0:
                armed[up] = True
            if armed[up] and s * (c - ema[i]) > 0 and s * (ema[i] - sma[i]) > 0 and closed.time() >= EARLIEST:
                armed[up] = False                     # the next signal needs a new pullback
                yield {"call": up, "stop": None, "entry_spot": c, "bar": b["time"], "day": day, "closed": closed}
                break


def ratchet_hit(playbook: "str | None", peak_pct: "float | None", return_pct: float) -> bool:
    """Once a pullback trade has been up TRADING_PULLBACK9_RATCHET_ARM_PCT, sell it on a give-back of
    TRADING_PULLBACK9_RATCHET_GIVEBACK_PCT points from its best return. Off at 0."""
    if not (playbook or "").startswith("PULLBACK9"):
        return False
    try:
        arm = float(os.getenv("TRADING_PULLBACK9_RATCHET_ARM_PCT", "0"))
        back = float(os.getenv("TRADING_PULLBACK9_RATCHET_GIVEBACK_PCT", "30"))
    except ValueError:
        return False
    peak = max(peak_pct or 0.0, return_pct)
    return arm > 0 and back > 0 and peak >= arm and return_pct <= peak - back


def take_profit_hit(playbook: "str | None", return_pct: float) -> bool:
    """A pullback position at or above TRADING_PULLBACK9_TAKE_PROFIT_PCT. 0 = no take profit."""
    try:
        target = float(os.getenv("TRADING_PULLBACK9_TAKE_PROFIT_PCT", "0"))
    except ValueError:
        return False
    return target > 0 and (playbook or "").startswith("PULLBACK9") and return_pct >= target


def breakeven_hit(playbook: "str | None", peak_pct: "float | None", return_pct: float) -> bool:
    """A pullback position that has been up TRADING_PULLBACK9_BREAKEVEN_ARM_PCT and is back to flat or worse. 0 = off."""
    try:
        arm = float(os.getenv("TRADING_PULLBACK9_BREAKEVEN_ARM_PCT", "0"))
    except ValueError:
        return False
    return arm > 0 and (playbook or "").startswith("PULLBACK9") and (peak_pct or 0.0) >= arm and return_pct <= 0


def max_trades() -> int:
    """Entries allowed per day (TRADING_PULLBACK9_MAX_TRADES). 0 = no limit."""
    try:
        return int(float(os.getenv("TRADING_PULLBACK9_MAX_TRADES", "1")))
    except ValueError:
        return 1


def bonus_trades() -> int:
    """Extra entries unlocked by winning (TRADING_PULLBACK9_BONUS_TRADES, default 0 = none)."""
    try:
        return max(0, int(float(os.getenv("TRADING_PULLBACK9_BONUS_TRADES", "0"))))
    except ValueError:
        return 0


def _closes(day: str, playbook: str = PLAYBOOK) -> list:
    """Today's filled pullback closes from the trade journal, oldest first. [] when it cannot be read."""
    import json
    from .position_recorder import TRADES_PATH
    out = []
    try:
        with open(TRADES_PATH, encoding="utf-8") as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if r.get("kind") == "close" and r.get("playbook") == playbook and r.get("filled")                         and str(r.get("t", ""))[:10] == day:
                    out.append(r)
    except OSError:
        return []
    return out


def win_to_continue() -> bool:
    """TRADING_WIN_TO_CONTINUE: after the first two trades, another only after the previous one won."""
    return os.getenv("TRADING_WIN_TO_CONTINUE", "false").lower() == "true"


def free_trades(name: str, default: int) -> int:
    """A model's trades that need no win first (`name` is its setting). 1 = the second needs the first to have won."""
    try:
        return max(1, int(float(os.getenv(name, str(default)))))
    except ValueError:
        return default


def chain_cap(closes: list, limit: int, free: int = 2) -> int:
    """`free` trades whatever happens, plus one for each win in a row from close number `free`, up to `limit`
    (0 = no limit). From that close on, a loss, a scratch or a missing dollar figure ends the chain."""
    wins = 0
    for r in closes[free - 1:]:
        if (r.get("realized_dollars") or 0) <= 0:
            break
        wins += 1
    return min(wins + free, limit) if limit > 0 else wins + free


def trades_taken(day: str, playbook: str = PLAYBOOK) -> int:
    """Trades a model has actually done on `day`, from the trade journal. An entry that never filled does not count:
    it wrote no filled open and has no close."""
    import json
    from .position_recorder import TRADES_PATH
    opens = closes = 0
    try:
        with open(TRADES_PATH, encoding="utf-8") as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if r.get("playbook") != playbook or str(r.get("t", ""))[:10] != day:
                    continue
                opens += r.get("kind") == "open" and bool(r.get("filled"))
                closes += r.get("kind") == "close" and not r.get("rejected")
    except OSError:
        return 0
    return max(opens, closes)


def daily_cap(day: str, closes: "list | None" = None) -> int:
    """Entries allowed on `day` (0 = no limit): max_trades(), plus the bonus entries only when every one of those first
    trades has closed with a profit. Anything unknown (no journal row, no dollar figure) leaves the bonus locked."""
    if win_to_continue():                     # replaces the bonus rule
        return chain_cap(_closes(day) if closes is None else closes, max_trades(),
                         free=free_trades("TRADING_PULLBACK9_FREE_TRADES", 2))
    base, extra = max_trades(), bonus_trades()
    if base <= 0 or extra <= 0:
        return base
    done = _closes(day) if closes is None else closes
    won = len(done) >= base and all((r.get("realized_dollars") or 0) > 0 for r in done[:base])
    return base + extra if won else base


def contracts() -> int:
    """Spreads per entry (TRADING_PULLBACK9_CONTRACTS, default 1). Anything unreadable or below 1 is 1."""
    try:
        return max(1, int(float(os.getenv("TRADING_PULLBACK9_CONTRACTS", "1"))))
    except ValueError:
        return 1


def _bars(now: datetime) -> list:
    """Completed 5-minute QQQ bars for today and the few sessions before it."""
    import httpx
    from . import tradier_orders
    r = httpx.get(f"{tradier_orders._base()}/markets/timesales",
                  params={"symbol": "QQQ", "interval": "5min", "start": f"{now - timedelta(days=7):%Y-%m-%d} 09:30",
                          "end": f"{now:%Y-%m-%d %H:%M}", "session_filter": "open"},
                  headers=tradier_orders._headers(), timeout=10.0)
    r.raise_for_status()
    data = ((r.json() or {}).get("series") or {}).get("data") or []
    if isinstance(data, dict):
        data = [data]
    out = []
    for b in data:
        row = {"time": str(b["time"]), **{k: float(b[k]) for k in ("high", "low", "close")},
               "volume": float(b.get("volume") or 0)}
        if _t(row) + timedelta(minutes=5) <= now.replace(tzinfo=None):      # completed bars only
            out.append(row)
    return out


def candidate(now: datetime, last_entry: dtime, bars: "list | None" = None, after: "str | None" = None) -> "dict | None":
    """A signal fresh enough to trade now, or None. Raises on a data failure (the caller logs and skips)."""
    if now.weekday() >= 5 or now.time() < EARLIEST:
        return None
    found = None
    for sig in signals(_bars(now) if bars is None else bars, f"{now:%Y-%m-%d}", last_entry):
        found = sig                                               # the newest one
    if found is None or now.replace(tzinfo=None) - found.pop("closed") > FRESH:
        return None
    if after and found["bar"] <= after:                           # already traded this signal (or an older one)
        return None
    return found
