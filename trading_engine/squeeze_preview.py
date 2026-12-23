"""Second model, forward test: the 5-bar volatility squeeze. It logs what the trade would have done; it NEVER places an order.

RULES (the owner's note, 2026-12-23, then tuned the same day). 5-minute bars: Bollinger (20, 2 SD) inside Keltner (20 EMA,
2.0 x 20 ATR) on each of the 5 bars before the signal bar; the signal bar closes above the upper Bollinger band and above
the session VWAP (call), or the mirror (put); it closes between 10:30 and 14:30 ET.

TRADE. ATM debit vertical, width 2, bought at the real ask. Sold at the real bid: +100%, -40%, back to flat after +25%,
or 15:45. One at a time; no new one after two losses in a day. The opposite side is marked by the same rules as a control.

EVIDENCE. 60-session replay, modelled prices: 33 trades, +$436 a contract (+$267 on the 40 sessions it was chosen on,
+$169 on the other 20), $192 without its 3 best days. It is the best of about 1,500 versions, so expect less live.
Score with scripts/squeeze_scorecard.py. Off with TRADING_SQUEEZE_PREVIEW=false.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

NY = ZoneInfo("America/New_York")
ENABLED = os.getenv("TRADING_SQUEEZE_PREVIEW", "true").lower() == "true"
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PATH = os.getenv("TRADING_SQUEEZE_PATH", os.path.join(_ROOT, "squeeze_signals.jsonl"))
STATE_PATH = os.getenv("TRADING_SQUEEZE_STATE_PATH", os.path.join(_ROOT, "squeeze_state.json"))

PERIOD, COIL, WIDTH = 20, 5, 2.0
FIRST, LAST, FORCE = dtime(10, 30), dtime(14, 30), dtime(15, 45)
KELTNER_ATR, TARGET, STOP, ARM = 2.0, 1.00, 0.40, 0.25
RULES = "coil5-kc2-tp100"   # stamped on every row, so records from different rule sets are never mixed


def _end(bar: dict) -> datetime:
    return datetime.strptime(bar["time"][:19].replace("T", " "), "%Y-%m-%d %H:%M:%S") + timedelta(minutes=5)


def _ema(values: list, n: int) -> list:
    k, out = 2.0 / (n + 1), []
    for v in values:
        out.append(v if not out else out[-1] + k * (v - out[-1]))
    return out


def signal(bars: list) -> "bool | None":
    """True (call), False (put) or None for the LAST bar of `bars`: completed 5-minute bars, several sessions, oldest first."""
    if len(bars) < PERIOD + COIL + 1 or not FIRST <= _end(bars[-1]).time() <= LAST:
        return None
    close = [b["close"] for b in bars]
    true_range = [bars[0]["high"] - bars[0]["low"]] + [
        max(b["high"] - b["low"], abs(b["high"] - p), abs(b["low"] - p)) for b, p in zip(bars[1:], close)]
    kc_mid = _ema(close, PERIOD)

    def bands(i: int) -> tuple:
        window = close[i - PERIOD + 1:i + 1]
        sma = sum(window) / PERIOD
        sd = (sum((x - sma) ** 2 for x in window) / PERIOD) ** 0.5
        atr = sum(true_range[i - PERIOD + 1:i + 1]) / PERIOD
        return sma, sma + 2 * sd, sma - 2 * sd, kc_mid[i] + KELTNER_ATR * atr, kc_mid[i] - KELTNER_ATR * atr

    i = len(bars) - 1
    for j in range(i - COIL, i):
        _, upper, lower, kc_upper, kc_lower = bands(j)
        if not (upper < kc_upper and lower > kc_lower):
            return None
    _, upper, lower, _, _ = bands(i)
    today = [b for b in bars if b["time"][:10] == bars[i]["time"][:10]]
    volume = sum(b["volume"] for b in today)
    if volume <= 0:
        return None
    vwap = sum((b["high"] + b["low"] + b["close"]) / 3 * b["volume"] for b in today) / volume
    if close[i] > upper and close[i] > vwap:
        return True
    if close[i] < lower and close[i] < vwap:
        return False
    return None


def exit_reason(entry: float, bid: float, armed: bool, t: dtime) -> "str | None":
    if t >= FORCE:
        return "FORCE"
    if bid <= entry * (1 - STOP):
        return "STOP"
    if bid >= entry * (1 + TARGET):
        return "TARGET"
    if armed and bid <= entry:
        return "BREAKEVEN"
    return None


def mark(state: dict, books: dict, t: dtime) -> list:
    """Apply one set of real quotes to the open legs; returns the exit rows. Pure apart from `state`."""
    rows = []
    for leg in state.get("open", []):
        bid = (books.get(leg["side"]) or {}).get("bid")
        if bid is None:
            continue
        why = exit_reason(leg["entry"], bid, leg["armed"], t)
        leg["armed"] = leg["armed"] or bid >= leg["entry"] * (1 + ARM)
        if why:
            leg["done"] = True
            pnl = round(bid - leg["entry"], 2)
            if leg["chosen"] and pnl < 0:
                state["losses"] = state.get("losses", 0) + 1
            rows.append({"kind": "exit", "side": leg["side"], "chosen": leg["chosen"], "reason": why,
                         "entry": leg["entry"], "exit": bid, "per_share": pnl, "signal_bar": leg["bar"]})
    state["open"] = [leg for leg in state.get("open", []) if not leg.get("done")]
    return rows


def _load_state(day: str) -> dict:
    try:
        with open(STATE_PATH, encoding="utf-8") as fh:
            st = json.load(fh)
        if st.get("day") == day:
            return st
    except (OSError, ValueError):
        pass
    return {"day": day}


def _append(row: dict) -> None:
    with open(PATH, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(row) + "\n")


def observe(now: "datetime | None" = None) -> None:
    """Called once a cycle: marks an open paper trade on real quotes, then looks for a signal. Never raises."""
    if not ENABLED:
        return
    try:
        now = now or datetime.now(NY)
        t = now.time()
        if now.weekday() >= 5 or t < FIRST or t > dtime(15, 59):
            return
        from .orb_preview import _spread_books
        from .pullback9 import _bars
        day = now.strftime("%Y-%m-%d")
        state = _load_state(day)
        stamp = {"t": now.isoformat(timespec="seconds"), "day": day, "rules": RULES}
        for spot in sorted({leg["spot"] for leg in state.get("open", [])}):
            for row in mark(state, _spread_books(spot, WIDTH), t):
                _append({**stamp, **row})

        done = (now.hour * 60 + now.minute - (9 * 60 + 30)) // 5          # 5-minute bars completed so far today
        if not any(leg["chosen"] for leg in state.get("open", [])) and state.get("losses", 0) < 2 \
                and t < dtime(14, 36) and state.get("checked", 0) < done:
            bars = _bars(now)
            fresh = bars and timedelta(0) <= now.replace(tzinfo=None) - _end(bars[-1]) <= timedelta(minutes=4)
            if fresh:
                state["checked"] = done
                call = signal(bars)
                if call is not None:
                    spot = bars[-1]["close"]
                    books = _spread_books(spot, WIDTH)
                    _append({**stamp, "kind": "signal", "side": "CALL" if call else "PUT", "bar": bars[-1]["time"],
                             "spot": spot, "books": books})
                    control = [leg for leg in state.get("open", []) if not leg["chosen"]]
                    for side in ("call", "put"):
                        ask = (books.get(side) or {}).get("ask")
                        if ask and ask > 0:
                            control.append({"side": side, "chosen": (side == "call") == call, "entry": ask,
                                            "spot": spot, "armed": False, "bar": bars[-1]["time"]})
                    state["open"] = control
        with open(STATE_PATH, "w", encoding="utf-8") as fh:
            json.dump(state, fh)
    except Exception:
        logger.warning("Squeeze preview skipped this cycle.", exc_info=True)
