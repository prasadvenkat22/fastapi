"""Prior-day high/low breakout PREVIEW ("PDHL go"): logs what the trade would have done. It never places an order.

WHY. scripts/strategy_sweep.py tested 21 rules x 4 exits (84 combinations) on 60 sessions with vol calibrated to the real
quotes and a coin-flip control for each. Most rules, including every rule the engine uses, lost to their own coin flip. One
survived: a close beyond YESTERDAY's high or low, followed. Under SL-35/TP+40 it made about +$5.40/session (t=+2.4, positive
in every third, still +$3.40 with a doubled half-spread). Best of 84 tries is NOT significant once corrected, and the pricing
is modelled, so this records real-quote forward evidence and trades nothing. Pre-registered 2026-12-11; rules are never refitted.

RULES. The first completed 5-minute bar from 09:45 to 14:00 ET that closes above the prior day's high (call) or below the
prior day's low (put) is the signal; one signal a day. Hypothetical trade: ATM debit vertical, width 2, entered at the quoted
ask in the cycle the bar completes. Exit, checked at each completed 5-minute bar from the real quotes of the HELD strikes:
bid <= -35% of the entry -> exit at the bid; mid >= +40% -> exit at mid - 0.01; 15:45 -> the bid. BOTH sides are tracked from
the same bar so the inverse (the other side) and the coin-flip control (their average) can be scored.

TAG (2026-12-13): each signal also carries inside_day (prior range < 0.6 x ATR10), prior_range and atr10. It is logged, never
applied: a 60-session replay found the same breakout stronger on compressed days (16 trades, t +1.0, not significant), so the
forward rows can score it with and without. The rule is not refitted.

ALT EXITS (2026-12-13): beside the -35%/+40% exit, two hypothetical exits that tested best in scripts/model_compare.py are
tracked from the same marks: A18 = stop only (0.20 ATR on the underlying), hold to 15:45; A17 = sell half at +0.30 ATR, stop to
breakeven, rest out on a 5-minute close through the 9-EMA. Logged as kind "alt_exit"; the scorecard prints them as information
and the verdict still uses the -35/+40 exit. Mark rows now carry the underlying "spot".

Rows (pdhl_signals.jsonl): "session" (one a day, so no-signal days count), "signal", "mark" (per bar, both sides), "exit"
(per side, with the hypothetical $ per share). Every public function swallows its errors. Off with TRADING_PDHL_PREVIEW=false.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

NY = ZoneInfo("America/New_York")
ENABLED = os.getenv("TRADING_PDHL_PREVIEW", "true").lower() == "true"
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PATH = os.getenv("TRADING_PDHL_PATH", os.path.join(_ROOT, "pdhl_signals.jsonl"))
STATE_PATH = os.getenv("TRADING_PDHL_STATE_PATH", os.path.join(_ROOT, "pdhl_state.json"))
WIDTH = 2.0
ENTRY_START, ENTRY_END, FORCE = dtime(9, 45), dtime(14, 0), dtime(15, 45)
STOP_PCT, TP_PCT, TP_SHAVE = -35.0, 40.0, 0.01


def signal_for(bars: list, prior: "dict | None", state: dict) -> "dict | None":
    """Pure. First completed bar in the entry window closing beyond yesterday's high/low; once a day."""
    if not prior or state.get("signalled"):
        return None
    for j in range(state.get("seen", 0), len(bars)):
        b = bars[j]
        t = datetime.strptime(b["time"][:19].replace("T", " "), "%Y-%m-%d %H:%M:%S")
        state["seen"] = j + 1
        if not (ENTRY_START <= t.time() <= ENTRY_END):     # bar START time, as in the replay: the first eligible bar is 09:45-09:50
            continue
        c = float(b["close"])
        if c > prior["high"] or c < prior["low"]:
            state["signalled"] = True
            return {"call": c > prior["high"], "bar": b["time"], "spot": c,
                    "prior_high": prior["high"], "prior_low": prior["low"],
                    "inside_day": prior.get("inside_day"), "prior_range": prior.get("range"), "atr10": prior.get("atr10")}
    return None


def exit_check(entry: float, bid: "float | None", mid: "float | None", t: dtime) -> "tuple | None":
    """Pure. (reason, exit price per share) or None. Needs a real two-sided quote; no quote -> no decision."""
    if entry <= 0 or bid is None or mid is None:
        return None
    if bid / entry - 1 <= STOP_PCT / 100.0:
        return "STOP", bid
    if mid / entry - 1 >= TP_PCT / 100.0:
        return "TP", round(mid - TP_SHAVE, 4)
    if t >= FORCE:
        return "FORCE", bid
    return None


INSIDE_RATIO = 0.6      # pre-registered 2026-12-13: prior range < 0.6 x ATR10 tags the signal "inside_day"; a TAG, never a filter


def compression(rows: list) -> dict:
    """Pure. rows = completed daily bars, oldest first, each with high/low/close. Prior day's range, the 10-day ATR up to
    and including it (true range vs the close before), and inside_day = range < INSIDE_RATIO x ATR10. None when under 11 days."""
    if len(rows) < 11:
        return {"range": None, "atr10": None, "inside_day": None}
    trs = [max(float(r["high"]) - float(r["low"]), abs(float(r["high"]) - float(p["close"])), abs(float(r["low"]) - float(p["close"])))
           for p, r in zip(rows[-11:-1], rows[-10:])]
    atr = sum(trs) / 10.0
    rng = float(rows[-1]["high"]) - float(rows[-1]["low"])
    return {"range": round(rng, 4), "atr10": round(atr, 4), "inside_day": bool(atr > 0 and rng < INSIDE_RATIO * atr)}


ALT_STOP_ATR, ALT_SCALE_ATR = 0.20, 0.30     # pre-registered 2026-12-13 from scripts/model_compare.py (variants 17 and 18)


def ema(values: list, span: int = 9) -> "float | None":
    """Pure. Exponential average (adjust=False) of a list of closes, or None when empty."""
    if not values:
        return None
    k, e = 2.0 / (span + 1), float(values[0])
    for v in values[1:]:
        e = k * float(v) + (1 - k) * e
    return e


def alt_open(name: str, direction: int, spot: float, entry: float, atr10: "float | None") -> "dict | None":
    """Pure. A hypothetical alternative exit tracked beside the real-quote -35%/+40% one. name A18 = stop only, hold to 15:45;
    A17 = sell half at +0.30 ATR, stop to breakeven, rest exits on a 5-minute close through the 9-EMA. Stop = 0.20 ATR on the
    UNDERLYING from the entry spot. None when there is no ATR or no entry price."""
    if not atr10 or not entry:
        return None
    return {"name": name, "d": direction, "s0": spot, "R": ALT_STOP_ATR * atr10, "scale": ALT_SCALE_ATR * atr10, "entry": entry,
            "left": 1.0, "banked": 0.0, "stop": -ALT_STOP_ATR * atr10, "open": True}


def alt_step(leg: dict, spot: float, ema9: "float | None", bid: "float | None", t: dtime) -> "dict | None":
    """Pure. Advance one alternative-exit leg on a completed 5-minute bar. Returns {"reason","per_share"} when it closes.
    Needs a real bid; no quote, no decision. Checked at bar closes, like the replay."""
    if not leg.get("open") or bid is None:
        return None
    m = leg["d"] * (spot - leg["s0"])
    if leg["name"] == "A17" and m >= leg["scale"]:
        if leg["left"] == 1.0:
            leg["banked"] += 0.5 * (bid - leg["entry"])
            leg["left"] = 0.5
        leg["stop"] = max(leg["stop"], 0.0)
    reason = None
    if m <= leg["stop"]:
        reason = "STOP"
    elif t >= FORCE:
        reason = "FORCE"
    elif leg["name"] == "A17" and leg["left"] < 1.0 and ema9 is not None and leg["d"] * (spot - ema9) < 0:
        reason = "TRAIL"
    if not reason:
        return None
    leg["open"] = False
    return {"reason": reason, "per_share": round(leg["banked"] + leg["left"] * (bid - leg["entry"]), 4)}


def _strikes(spot: float) -> dict:
    atm = float(round(spot))
    return {"call": (atm, atm + WIDTH), "put": (atm, atm - WIDTH)}


def _book(strikes: tuple, cp: str) -> dict:
    from . import tradier_orders
    from .data_feed import today_expiry
    from .quote_recorder import spread_quote
    ex = today_expiry()
    ls, ss = (tradier_orders.occ_symbol("QQQ", ex, cp, strikes[0]), tradier_orders.occ_symbol("QQQ", ex, cp, strikes[1]))
    return spread_quote(tradier_orders.quotes([ls, ss]), ls, ss) or {"bid": None, "ask": None, "mid": None}


def _prior_day(now: datetime) -> "dict | None":
    import httpx
    from . import tradier_orders
    today = now.strftime("%Y-%m-%d")
    r = httpx.get(f"{tradier_orders._base()}/markets/history",
                  params={"symbol": "QQQ", "interval": "daily", "start": (now - timedelta(days=30)).strftime("%Y-%m-%d"),
                          "end": today}, headers=tradier_orders._headers(), timeout=10.0)
    r.raise_for_status()
    rows = ((r.json() or {}).get("history") or {}).get("day") or []
    rows = [rows] if isinstance(rows, dict) else rows
    rows = [d for d in rows if str(d.get("date")) < today]
    return {"high": float(rows[-1]["high"]), "low": float(rows[-1]["low"]), "date": rows[-1]["date"],
            **compression(rows)} if rows else None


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
    """Called once a cycle. Cheap unless a new 5-minute bar has completed. Never raises."""
    if not ENABLED:
        return
    try:
        from .orb_preview import _bars_today
        now = now or datetime.now(NY)
        t = now.time()
        if now.weekday() >= 5 or t < dtime(9, 45) or t > dtime(15, 59):
            return
        day = now.strftime("%Y-%m-%d")
        state = _load_state(day)
        done = int(((now.hour * 60 + now.minute) - (9 * 60 + 30)) // 5)
        if state.get("fetched_bars", 0) >= done:
            return
        state["fetched_bars"] = done
        stamp = datetime.now(NY).isoformat(timespec="seconds")
        if "prior" not in state:
            state["prior"] = _prior_day(now)
        if not state.get("session_logged") and state.get("prior"):
            state["session_logged"] = True
            _append({"t": stamp, "day": day, "kind": "session", "prior": state["prior"]})
        bars = _bars_today(now.replace(tzinfo=None) if now.tzinfo else now)
        sig = signal_for(bars, state.get("prior"), state)
        if sig:
            legs = {}
            for cp, strikes in _strikes(sig["spot"]).items():
                book = _book(strikes, cp)
                legs[cp] = {"long": strikes[0], "short": strikes[1], "entry": book.get("ask"), "open": book.get("ask") is not None}
            state["legs"], state["sig_call"], state["inside_day"] = legs, sig["call"], sig.get("inside_day")
            state["signal"] = {"call": sig["call"], "spot": sig["spot"], "atr10": sig.get("atr10"), "bar": sig["bar"],
                               "at": datetime.now(NY).timestamp()}                  # read by pdhl_live (off by default)
            state["alts"] = []
            for cp, leg in legs.items():
                for nm in ("A18", "A17"):
                    a = alt_open(nm, 1 if cp == "call" else -1, sig["spot"], leg.get("entry"), sig.get("atr10"))
                    if a:
                        a["cp"] = cp
                        state["alts"].append(a)
            _append({"t": stamp, "day": day, "kind": "signal", "side": "CALL" if sig["call"] else "PUT", **sig,
                     "books": {cp: {**{k: v for k, v in leg.items() if k != "open"}} for cp, leg in legs.items()}})
        for cp, leg in (state.get("legs") or {}).items():
            if not leg.get("open"):
                continue
            book = _book((leg["long"], leg["short"]), cp)
            if (leg["entry"] and book.get("bid") is not None):
                _append({"t": stamp, "day": day, "kind": "mark", "side": cp.upper(), "bid": book["bid"], "mid": book["mid"],
                         "ask": book.get("ask"), "entry": leg["entry"],
                         "spot": float(bars[-1]["close"]) if bars else None})
            res = exit_check(float(leg["entry"] or 0), book.get("bid"), book.get("mid"), now.time())
            if res:
                leg["open"] = False
                _append({"t": stamp, "day": day, "kind": "exit", "side": cp.upper(), "reason": res[0], "exit": res[1],
                         "entry": leg["entry"], "per_share": round(res[1] - leg["entry"], 4),
                         "chosen": (cp == "call") == bool(state.get("sig_call")), "inside_day": state.get("inside_day")})
        if bars:
            closes = [float(b["close"]) for b in bars]
            e9, books = ema(closes, 9), {}
            for a in state.get("alts") or []:
                if not a.get("open"):
                    continue
                if a["cp"] not in books:
                    leg = state["legs"][a["cp"]]
                    books[a["cp"]] = _book((leg["long"], leg["short"]), a["cp"])
                res = alt_step(a, closes[-1], e9, books[a["cp"]].get("bid"), now.time())
                if res:
                    _append({"t": stamp, "day": day, "kind": "alt_exit", "alt": a["name"], "side": a["cp"].upper(), "reason": res["reason"],
                             "entry": a["entry"], "per_share": res["per_share"], "chosen": (a["cp"] == "call") == bool(state.get("sig_call")),
                             "inside_day": state.get("inside_day")})
        with open(STATE_PATH, "w", encoding="utf-8") as fh:
            json.dump(state, fh)
    except Exception:
        logger.debug("PDHL preview skipped this cycle.", exc_info=True)
