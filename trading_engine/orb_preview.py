"""Opening-range-breakout PREVIEW: logs what an ORB trade would have done. It never places an order.

WHY. A 60-session backtest (scripts/replay_orb.py, 5-minute bars, formula-priced spreads) found ORB at about +$3/day with
the inverse control just as good, so no directional edge is established; filtered variants (B: prior-day range < 10-day ATR,
C: opening-range width 0.20-0.55 x ATR14) looked better but were picked after the fact. This records forward, real-priced
evidence: every breakout signal with BOTH spreads' real bid/ask (so the inverse control can be scored) and a hypothetical
exit, to orb_signals.jsonl. After ~30 real sessions, re-score it with the inverse control before anything trades it.

RULES (same as the backtest baseline). Opening range = 09:30-09:45 high/low (three 5-minute bars). The first completed
5-minute bar that closes above the range high and the session VWAP (below the low and VWAP for a put) before 10:45 is the
signal; one signal a day. Hypothetical trade: ATM debit vertical, width 2, entered at the quote in the cycle the signal bar completes
(the backtest used the next bar's open; the two differ by seconds).
Exits: stop when the underlying trades through the other side of the range; half off at +1.5R (R = entry spot to stop);
the rest on a 5-minute close beyond the 9-EMA; everything at 15:45. Filters are TAGGED on the signal, not applied, so the
unfiltered baseline and both filtered variants can be scored from the same rows.

CANDIDATE D (pre-registered 2026-12-11, before any forward data): the same signal on WIDTH_D = 4 spreads with filter B, exited
by the structural stop, half at 1.5R, and a 5-minute close beyond the 9-EMA at ANY time (the "EMA9 cut"). It came out of a
144-config backtest search whose selection had no predictive value (train/test rank correlation -0.03); it is recorded here
so it can be scored forward and never fitted afterwards. Its exits are logged as kind "exit_D" with width-4 books.

Nothing here touches a trade: every public function swallows its errors. Off with TRADING_ORB_PREVIEW=false.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import date, datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

NY = ZoneInfo("America/New_York")
ENABLED = os.getenv("TRADING_ORB_PREVIEW", "true").lower() == "true"
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PATH = os.getenv("TRADING_ORB_PATH", os.path.join(_ROOT, "orb_signals.jsonl"))
STATE_PATH = os.getenv("TRADING_ORB_STATE_PATH", os.path.join(_ROOT, "orb_preview_state.json"))
WIDTH = 2.0
WIDTH_D = 4.0


def _env_time(name: str, default: str) -> dtime:
    try:
        h, m = os.getenv(name, default).split(":")[:2]
        return dtime(int(h), int(m))
    except (ValueError, TypeError):
        h, m = default.split(":")
        return dtime(int(h), int(m))


def _range_bars() -> int:
    """Opening range in 5-minute bars from TRADING_ORB_RANGE_MIN (default 15 = 09:30, 09:35, 09:40). 5..60, multiples of 5."""
    try:
        m = int(float(os.getenv("TRADING_ORB_RANGE_MIN", "15")))
    except ValueError:
        m = 15
    return m // 5 if 5 <= m <= 60 and m % 5 == 0 else 3


RANGE_BARS = _range_bars()
ENTRY_END = _env_time("TRADING_ORB_ENTRY_END", "10:45")
FORCE = dtime(15, 45)


def _env_num(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except ValueError:
        return default


# Optional entry gates, OFF by default (0 = off). Both need the move to be WITH the trade, measured in 5-minute bars:
#   VWAP slope: session VWAP now minus VWAP VWAP_SLOPE_BARS bars ago, in the trade's direction, must exceed VWAP_SLOPE_MIN ($).
#               12 bars = 1 hour of net-rising VWAP for a call (falling for a put): sustained institutional buying/selling.
#   ADDQ:       net breadth (trading_breadth_readings.net_ratio) now minus ADDQ_BARS bars ago, in the trade's direction,
#               must exceed ADDQ_MIN. A missing/stale reading blocks the entry (never trade on a guess).
# 60-session replay (scripts/replay_orb.py): 15-min range, entries to 12:00: baseline -0.47 $/day, VWAP 12 alone +8.83,
# VWAP 12 + ADDQ 3 +10.12, positive in both halves; the inverted trades about zero.
VWAP_SLOPE_BARS = int(_env_num("TRADING_ORB_VWAP_SLOPE_BARS", 0))
VWAP_SLOPE_MIN = _env_num("TRADING_ORB_VWAP_SLOPE_MIN", 0.0)
ADDQ_BARS = int(_env_num("TRADING_ORB_ADDQ_BARS", 0))
ADDQ_MIN = _env_num("TRADING_ORB_ADDQ_MIN", 0.0)
# ADDQ level gate, separate from the change gate above: a call needs net breadth ABOVE zero, a put BELOW zero.
ADDQ_LEVEL = os.getenv("TRADING_ORB_ADDQ_LEVEL", "false").lower() == "true"
WIDTH_LO, WIDTH_HI = 0.20, 0.55   # filter C, as a multiple of the 14-day ATR
# The pasted-note entry rules (2026-12-23), all OFF by default (0 / false).
BREAK_BUFFER = _env_num("TRADING_ORB_BREAK_BUFFER", 0.0)          # $ the close must clear the range by
REQUIRE_EMA9 = os.getenv("TRADING_ORB_REQUIRE_EMA9", "false").lower() == "true"
VOLUME_MULT = _env_num("TRADING_ORB_VOLUME_MULT", 0.0)            # breakout bar volume / average opening-range bar
MAX_WIDTH_ATR = _env_num("TRADING_ORB_MAX_WIDTH_ATR", 0.0)        # opening range over this share of the 14-day ATR: no trade
HALF_R = 1.5


def daily_context(days: list) -> "dict | None":
    """ATR14, ATR10 and the prior day's range from COMPLETED daily bars (oldest first, today excluded)."""
    try:
        if len(days) < 15:
            return None
        tr = []
        for i in range(1, len(days)):
            h, l, pc = float(days[i]["high"]), float(days[i]["low"]), float(days[i - 1]["close"])
            tr.append(max(h - l, abs(h - pc), abs(l - pc)))
        last = days[-1]
        closes = [float(d["close"]) for d in days]
        return {"atr14": sum(tr[-14:]) / 14.0, "atr10": sum(tr[-10:]) / 10.0,
                "prior_range": float(last["high"]) - float(last["low"]),
                "prior_close": closes[-1], "sma10_close": sum(closes[-10:]) / 10.0}
    except (KeyError, TypeError, ValueError):
        return None


def _ema(values: list, n: int = 9) -> list:
    k, out = 2.0 / (n + 1), []
    for v in values:
        out.append(v if not out else out[-1] + k * (v - out[-1]))
    return out


def _vwaps(bars: list) -> list:
    pv = vol = 0.0
    out = []
    for b in bars:
        tp = (b["high"] + b["low"] + b["close"]) / 3.0
        pv += tp * b["volume"]
        vol += b["volume"]
        out.append(pv / vol if vol > 0 else b["close"])
    return out


def _t(b: dict) -> datetime:
    return datetime.strptime(b["time"][:19].replace("T", " "), "%Y-%m-%d %H:%M:%S")


def _gates(bars: list, vw: list, j: int, up: bool, addq) -> "tuple[bool, dict]":
    """(passes, evidence) for the optional VWAP-slope and ADDQ gates at bar j, for a call (up) or put. Pure."""
    sgn = 1.0 if up else -1.0
    ev: dict = {}
    if VWAP_SLOPE_BARS > 0:
        if j - VWAP_SLOPE_BARS < 0:
            return False, ev
        ev["vwap_slope"] = round(sgn * (vw[j] - vw[j - VWAP_SLOPE_BARS]), 4)
        if ev["vwap_slope"] <= VWAP_SLOPE_MIN:
            return False, ev
    if ADDQ_LEVEL:
        level = None if addq is None else addq(_t(bars[j]) + timedelta(minutes=5))
        if level is None:
            return False, ev
        ev["addq_level"] = round(level, 4)
        if sgn * level <= 0:
            return False, ev
    if ADDQ_BARS > 0:
        if addq is None or j - ADDQ_BARS < 0:
            return False, ev
        close = lambda k: _t(bars[k]) + timedelta(minutes=5)
        now_v, then_v = addq(close(j)), addq(close(j - ADDQ_BARS))
        if now_v is None or then_v is None:
            return False, ev
        ev["addq_change"] = round(sgn * (now_v - then_v), 4)
        if ev["addq_change"] <= ADDQ_MIN:
            return False, ev
    return True, ev


def step(bars: list, ctx: "dict | None", state: dict, addq=None) -> tuple:
    """Pure core. `bars` are COMPLETED 5-minute bars of one session (dicts: time, open, high, low, close, volume).
    Returns (state, events). state carries: day, orh, orl, signal (dict or None), half_done, closed, seen."""
    events = []
    if len(bars) < RANGE_BARS:
        return state, events
    rg = bars[:RANGE_BARS]
    state.setdefault("orh", max(b["high"] for b in rg))
    state.setdefault("orl", min(b["low"] for b in rg))
    orh, orl = state["orh"], state["orl"]
    vw, e9 = _vwaps(bars), _ema([b["close"] for b in bars])
    for j in range(state.get("seen", RANGE_BARS), len(bars)):
        b, t = bars[j], _t(bars[j])
        sig = state.get("signal")
        if sig is None:
            if t.time() >= ENTRY_END or state.get("signalled"):
                state["seen"] = j + 1
                continue
            up = b["close"] > orh + BREAK_BUFFER and b["close"] > vw[j]
            dn = b["close"] < orl - BREAK_BUFFER and b["close"] < vw[j]
            if REQUIRE_EMA9:
                up, dn = up and b["close"] > e9[j], dn and b["close"] < e9[j]
            if VOLUME_MULT > 0 and b["volume"] < VOLUME_MULT * sum(x["volume"] for x in rg) / len(rg):
                up = dn = False
            if MAX_WIDTH_ATR > 0 and not (ctx and ctx.get("atr14") and orh - orl <= MAX_WIDTH_ATR * ctx["atr14"]):
                up = dn = False                        # too wide, or no ATR to judge it by
            gate_ev: dict = {}
            if (up or dn) and (VWAP_SLOPE_BARS > 0 or ADDQ_BARS > 0 or ADDQ_LEVEL):
                ok, gate_ev = _gates(bars, vw, j, up, addq)
                if not ok:
                    up = dn = False
            if up or dn:
                width = orh - orl
                ratio = width / ctx["atr14"] if ctx and ctx.get("atr14") else None
                stop = orl if up else orh
                state["signalled"] = True
                state["signal"] = sig = {"call": bool(up), "bar": b["time"], "spot": b["close"], "stop": stop,
                                         "risk": abs(b["close"] - stop), "entry_spot": b["close"]}
                events.append({"kind": "signal", "side": "CALL" if up else "PUT", "bar_close": b["close"],
                               "orh": orh, "orl": orl, "range": round(width, 3), "vwap": round(vw[j], 3),
                               "stop_level": stop, "risk_underlying": round(sig["risk"], 3),
                               "or_width_over_atr14": None if ratio is None else round(ratio, 3),
                               "filter_C_width": None if ratio is None else WIDTH_LO <= ratio <= WIDTH_HI,
                               "filter_B_prior_lt_atr10": None if not ctx else ctx["prior_range"] < ctx["atr10"], **gate_ev})
            state["seen"] = j + 1
            continue
        state["seen"] = j + 1
        up, risk = sig["call"], max(sig["risk"], 0.10)
        entry = sig["entry_spot"]
        why = None
        if state.get("closed"):
            pass
        elif t.time() >= FORCE:
            why = "FORCE"
        elif (b["low"] <= sig["stop"]) if up else (b["high"] >= sig["stop"]):
            why = "STOP"
        else:
            fav = (b["high"] - entry) if up else (entry - b["low"])
            if not state.get("half_done") and fav >= HALF_R * risk:
                state["half_done"] = True
                events.append({"kind": "exit", "reason": "HALF_1.5R", "bar_close": b["close"], "leg": 0.5})
            if state.get("half_done") and ((b["close"] < e9[j]) if up else (b["close"] > e9[j])):
                why = "EMA9_TRAIL"
        if why:
            state["closed"] = True
            events.append({"kind": "exit", "reason": why, "bar_close": b["close"], "bar_low": b["low"],
                           "bar_high": b["high"], "leg": 0.5 if state.get("half_done") else 1.0})
        # candidate D: same entry, but a close beyond the 9-EMA against us exits at any time
        if state.get("d_closed"):
            continue
        dwhy = None
        if t.time() >= FORCE:
            dwhy = "FORCE"
        elif (b["low"] <= sig["stop"]) if up else (b["high"] >= sig["stop"]):
            dwhy = "STOP"
        else:
            fav = (b["high"] - entry) if up else (entry - b["low"])
            if not state.get("d_half") and fav >= HALF_R * risk:
                state["d_half"] = True
                events.append({"kind": "exit_D", "reason": "HALF_1.5R", "bar_close": b["close"], "leg": 0.5})
            if (b["close"] < e9[j]) if up else (b["close"] > e9[j]):
                dwhy = "EMA9_CUT"
        if dwhy:
            state["d_closed"] = True
            events.append({"kind": "exit_D", "reason": dwhy, "bar_close": b["close"], "bar_low": b["low"],
                           "bar_high": b["high"], "leg": 0.5 if state.get("d_half") else 1.0})
    return state, events


def _strikes(spot: float, width: float = WIDTH) -> dict:
    atm = float(round(spot))
    return {"call": (atm, atm + width), "put": (atm, atm - width)}


def _spread_books(spot: float, width: float = WIDTH) -> dict:
    """Real bid/ask/mid of the call and put vertical at the strikes around `spot`. {} on any failure."""
    from . import tradier_orders
    from .data_feed import today_expiry
    out, syms, plan = {}, [], {}
    expiry = today_expiry()
    for cp, (lk, sk) in _strikes(spot, width).items():
        ls, ss = (tradier_orders.occ_symbol("QQQ", expiry, cp, lk), tradier_orders.occ_symbol("QQQ", expiry, cp, sk))
        plan[cp] = (lk, sk, ls, ss)
        syms += [ls, ss]
    q = tradier_orders.quotes(syms)
    from .quote_recorder import spread_quote
    for cp, (lk, sk, ls, ss) in plan.items():
        out[cp] = dict(long=lk, short=sk, **(spread_quote(q, ls, ss) or {"bid": None, "ask": None, "mid": None}))
    return out


def _bars_today(now: datetime) -> list:
    import httpx
    from . import tradier_orders
    day = now.strftime("%Y-%m-%d")
    r = httpx.get(f"{tradier_orders._base()}/markets/timesales",
                  params={"symbol": "QQQ", "interval": "5min", "start": f"{day} 09:30",
                          "end": now.strftime("%Y-%m-%d %H:%M"), "session_filter": "open"},
                  headers=tradier_orders._headers(), timeout=10.0)
    r.raise_for_status()
    data = ((r.json() or {}).get("series") or {}).get("data") or []
    if isinstance(data, dict):
        data = [data]
    out = []
    for b in data:
        try:
            st = datetime.strptime(str(b["time"])[:19].replace("T", " "), "%Y-%m-%d %H:%M:%S")
            if st + timedelta(minutes=5) <= now.replace(tzinfo=None):      # completed bars only
                out.append({"time": str(b["time"]), "open": float(b["open"]), "high": float(b["high"]),
                            "low": float(b["low"]), "close": float(b["close"]), "volume": float(b.get("volume") or 0)})
        except (KeyError, TypeError, ValueError):
            continue
    return out


def _daily(now: datetime) -> "dict | None":
    import httpx
    from . import tradier_orders
    start = (now - timedelta(days=45)).strftime("%Y-%m-%d")
    r = httpx.get(f"{tradier_orders._base()}/markets/history",
                  params={"symbol": "QQQ", "interval": "daily", "start": start, "end": now.strftime("%Y-%m-%d")},
                  headers=tradier_orders._headers(), timeout=10.0)
    r.raise_for_status()
    rows = ((r.json() or {}).get("history") or {}).get("day") or []
    if isinstance(rows, dict):
        rows = [rows]
    rows = [d for d in rows if str(d.get("date")) < now.strftime("%Y-%m-%d")]
    return daily_context(rows)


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


def _addq_provider(now: datetime):
    """addq(naive NY datetime) -> latest net breadth reading at or before it (None if none within 3 minutes). None on any failure."""
    try:
        import bisect
        from config.db_pgrs import SessionLocal
        from models_pgdb.trading_models import BreadthReading as BR
        midnight = now.astimezone(NY).replace(hour=0, minute=0, second=0, microsecond=0) if now.tzinfo else now.replace(
            hour=0, minute=0, second=0, microsecond=0, tzinfo=NY)
        db = SessionLocal()
        try:
            rows = db.query(BR.recorded_at, BR.net_ratio).filter(BR.recorded_at >= midnight).order_by(BR.recorded_at).all()
        finally:
            db.close()
        ts = [r[0].timestamp() for r in rows]
        vals = [float(r[1]) for r in rows]

        def addq(dt: datetime):
            t = (dt.replace(tzinfo=NY) if dt.tzinfo is None else dt).timestamp()
            k = bisect.bisect_right(ts, t) - 1
            return vals[k] if k >= 0 and t - ts[k] <= 180 else None
        return addq
    except Exception:
        logger.debug("ORB preview: breadth readings unavailable.", exc_info=True)
        return None


def observe(now: "datetime | None" = None) -> None:
    """Called once a cycle. Cheap unless a new 5-minute bar has completed. Never raises."""
    if not ENABLED:
        return
    try:
        now = now or datetime.now(NY)
        t = now.time()
        if now.weekday() >= 5 or t < dtime(9, 45) or t > dtime(15, 59):
            return
        day = now.strftime("%Y-%m-%d")
        state = _load_state(day)
        done = int(((now.hour * 60 + now.minute) - (9 * 60 + 30)) // 5)       # bars completed so far
        if state.get("fetched_bars", 0) >= done:
            return
        bars = _bars_today(now.replace(tzinfo=None) if now.tzinfo else now)
        state["fetched_bars"] = done
        if "ctx" not in state:
            state["ctx"] = _daily(now)
        state, events = step(bars, state.get("ctx"), state, _addq_provider(now) if ADDQ_BARS > 0 or ADDQ_LEVEL else None)
        if "orh" in state and not state.get("session_logged"):
            # one row a day, so sessions WITHOUT a breakout still count in the scorecard's denominator
            state["session_logged"] = True
            _append({"t": datetime.now(NY).isoformat(timespec="seconds"), "day": day, "kind": "session",
                     "orh": state["orh"], "orl": state["orl"], "ctx": state.get("ctx")})
        for ev in events:
            spot = ev.get("bar_close") or (bars[-1]["close"] if bars else None)
            row = {"t": datetime.now(NY).isoformat(timespec="seconds"), "day": day, **ev}
            for key, w in (("books", WIDTH), ("books_w4", WIDTH_D)):
                try:
                    row[key] = _spread_books(spot, w) if spot else {}
                except Exception:
                    row[key] = {}
            _append(row)
        with open(STATE_PATH, "w", encoding="utf-8") as fh:
            json.dump(state, fh)
    except Exception:
        logger.debug("ORB preview skipped this cycle.", exc_info=True)
