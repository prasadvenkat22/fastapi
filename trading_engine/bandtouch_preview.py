"""Band-touch exit grid, log-only. The engine's real band-touch trades (124, -$636, t -2.1) win ~48% at +25% / lose at -37%,
a 58% hurdle, and the trade table has no price path, so no other stop / take-profit can be scored from it.

Every real BAND_TOUCH position the engine opens becomes a SHADOW trade here. The shadow keeps being marked from the real quotes of the
held strikes AFTER the real exit, and each (take-profit, stop) pair in the grid below is scored independently on the same path, exiting
at the bid (no midpoint credit). Nothing here places an order or changes an exit; the engine's own exit still rules the real position.

Logs to bandtouch_shadow.jsonl; scripts/bandtouch_scorecard.py reads it. Forward-only: it needs the live engine to open trades.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, time as dtime
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

NY = ZoneInfo("America/New_York")
ENABLED = os.getenv("TRADING_BANDTOUCH_PREVIEW", "true").lower() == "true"
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PATH = os.getenv("TRADING_BANDTOUCH_PATH", os.path.join(_ROOT, "bandtouch_shadow.jsonl"))
STATE_PATH = os.getenv("TRADING_BANDTOUCH_STATE_PATH", os.path.join(_ROOT, "bandtouch_shadow_state.json"))
FORCE = dtime(15, 45)

TAKE_PROFITS = (15.0, 25.0, 40.0, 60.0, None)       # percent of the entry debit; None = no take profit
STOPS = (-20.0, -35.0, -50.0, None)                 # None = no stop (held to FORCE)
GRID = tuple((tp, sl) for tp in TAKE_PROFITS for sl in STOPS)


def label(tp: "float | None", sl: "float | None") -> str:
    return f"tp{'-' if tp is None else int(tp)}_sl{'-' if sl is None else int(abs(sl))}"


def step(variant: dict, ret_pct: float, bid: float, t: dtime) -> "dict | None":
    """Pure. Advance one grid variant on a new bid. Returns {"reason","per_share"} once, when it exits, else None."""
    if not variant.get("open"):
        return None
    reason = None
    if variant["sl"] is not None and ret_pct <= variant["sl"]:
        reason = "STOP"
    elif variant["tp"] is not None and ret_pct >= variant["tp"]:
        reason = "TP"
    elif t >= FORCE:
        reason = "FORCE"
    if reason is None:
        return None
    variant["open"] = False
    return {"reason": reason, "per_share": round(bid - variant["entry"], 4)}


def new_shadow(day: str, cp: str, long_k: float, short_k: float, entry: float, spot: "float | None", opened: str) -> dict:
    return {"day": day, "cp": cp, "long": float(long_k), "short": float(short_k), "entry": float(entry), "spot": spot,
            "opened": opened, "variants": [{"name": label(tp, sl), "tp": tp, "sl": sl, "entry": float(entry), "open": True}
                                            for tp, sl in GRID]}


def _load() -> dict:
    try:
        with open(STATE_PATH, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {"shadows": []}


def _save(st: dict) -> None:
    with open(STATE_PATH, "w", encoding="utf-8") as fh:
        json.dump(st, fh)


def _append(row: dict) -> None:
    with open(PATH, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(row) + "\n")


def start(position, fill_price: "float | None", spot: "float | None" = None) -> None:
    """Called when the engine opens a band-touch position. Never raises."""
    if not ENABLED or position is None:
        return
    try:
        if not str(getattr(position, "playbook", "") or "").startswith("BAND_TOUCH"):
            return
        entry = float(fill_price if fill_price else position.entry_net_debit)
        cp = "call" if "CALL" in str(position.strategy).upper() else "put"
        now = datetime.now(NY)
        sh = new_shadow(now.strftime("%Y-%m-%d"), cp, position.long_strike, position.short_strike, entry, spot, now.isoformat(timespec="seconds"))
        st = _load()
        st["shadows"].append(sh)
        _save(st)
        _append({"t": sh["opened"], "day": sh["day"], "kind": "open", "cp": cp, "long": sh["long"], "short": sh["short"], "entry": entry, "spot": spot})
    except Exception:
        logger.debug("Band-touch shadow not started.", exc_info=True)


def _book(cp: str, long_k: float, short_k: float) -> dict:
    from . import tradier_orders
    from .data_feed import today_expiry
    from .quote_recorder import spread_quote
    ex = today_expiry()
    ls, ss = tradier_orders.occ_symbol("QQQ", ex, cp, long_k), tradier_orders.occ_symbol("QQQ", ex, cp, short_k)
    return spread_quote(tradier_orders.quotes([ls, ss]), ls, ss) or {"bid": None}


def observe(now: "datetime | None" = None) -> None:
    """Once a cycle: mark every open shadow and advance its grid variants. Never raises."""
    if not ENABLED:
        return
    try:
        now = now or datetime.now(NY)
        st = _load()
        live = [s for s in st["shadows"] if any(v["open"] for v in s["variants"]) and s["day"] == now.strftime("%Y-%m-%d")]
        st["shadows"] = live                      # a shadow never outlives its session (0DTE expiry)
        if not live:
            _save(st)
            return
        stamp = now.isoformat(timespec="seconds")
        for s in live:
            bid = _book(s["cp"], s["long"], s["short"]).get("bid")
            if bid is None:
                continue
            ret = (float(bid) / s["entry"] - 1.0) * 100.0
            _append({"t": stamp, "day": s["day"], "kind": "mark", "opened": s["opened"], "cp": s["cp"], "bid": bid, "ret_pct": round(ret, 2)})
            for v in s["variants"]:
                res = step(v, ret, float(bid), now.time())
                if res:
                    _append({"t": stamp, "day": s["day"], "kind": "exit", "opened": s["opened"], "cp": s["cp"], "variant": v["name"],
                             "tp": v["tp"], "sl": v["sl"], "reason": res["reason"], "entry": v["entry"], "per_share": res["per_share"]})
        _save(st)
    except Exception:
        logger.debug("Band-touch shadow skipped this cycle.", exc_info=True)
