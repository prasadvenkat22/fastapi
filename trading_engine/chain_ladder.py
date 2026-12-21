"""Strike-ladder recorder: the real bid/ask of QQQ's 0DTE calls and puts around the money, every cycle.

WHY. quotes.jsonl only stores the ATM spread, and ATM moves with the spot, so a held spread's real value after the
market moves cannot be read back from it (the held strikes were quoted on 18-33% of later rows). Every replay since has had
to reprice held strikes with a formula. This stores each leg's bid/ask for LADDER strikes either side of the money, so ANY
vertical (any width, any strike, any entry/exit time) can be priced from real quotes: spread bid = long bid - short ask,
spread ask = long ask - short bid.

One line per cycle to ladder.jsonl: {"t", "spot", "c": {strike: [bid, ask]}, "p": {strike: [bid, ask]}}. A single batched
quote request; independent of the trading engine and of its on/off switches. Nothing here touches a trade: every error is
swallowed. Off with TRADING_LADDER_RECORDER=false.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, time as dtime, timezone
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

NY = ZoneInfo("America/New_York")
ENABLED = os.getenv("TRADING_LADDER_RECORDER", "true").lower() == "true"
FIRST_ROW = dtime(9, 31)
LADDER = int(os.getenv("TRADING_LADDER_STRIKES", "5"))      # strikes each side of the money
PATH = os.getenv("TRADING_LADDER_PATH", os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "ladder.jsonl"))


def build_row(spot: float, quotes: dict, plan: dict, stamp: str) -> dict:
    """Pure. plan = {symbol: ('c'|'p', strike)}; keeps only legs with a sane two-sided quote."""
    row = {"t": stamp, "spot": round(float(spot), 2), "c": {}, "p": {}}
    for sym, (cp, strike) in plan.items():
        q = quotes.get(sym) or {}
        try:
            b, a = float(q["bid"]), float(q["ask"])
        except (KeyError, TypeError, ValueError):
            continue
        if b < 0 or a < b:
            continue
        row[cp][f"{strike:g}"] = [round(b, 2), round(a, 2)]
    return row


def spread_price(row: dict, call: bool, long_k: float, short_k: float) -> "dict | None":
    """Real bid/ask/mid of the vertical at these strikes from one ladder row, or None if a leg is missing."""
    side = row.get("c" if call else "p") or {}
    lg, sh = side.get(f"{long_k:g}"), side.get(f"{short_k:g}")
    if not lg or not sh:
        return None
    bid, ask = lg[0] - sh[1], lg[1] - sh[0]
    return {"bid": round(bid, 3), "ask": round(ask, 3), "mid": round((bid + ask) / 2.0, 3)}


def record(now: "datetime | None" = None) -> None:
    """Append this cycle's ladder. Never raises."""
    if not ENABLED:
        return
    try:
        from . import tradier_orders
        from .data_feed import today_expiry, fetch_qqq_spot
        now = now or datetime.now(NY)
        # From 09:31, not 09:30: in the first seconds the spot and option quotes are still the pre-open ones (Dec 17: the
        # 09:30 row read 638.85 while QQQ opened near 651), which would feed a stale price into any replay of the opening bars.
        if now.weekday() >= 5 or not (FIRST_ROW <= now.time() <= dtime(16, 0)):
            return
        spot = float(fetch_qqq_spot())
        atm = float(round(spot))
        expiry = today_expiry()
        plan = {}
        for i in range(-LADDER, LADDER + 1):
            k = atm + i
            plan[tradier_orders.occ_symbol("QQQ", expiry, "call", k)] = ("c", k)
            plan[tradier_orders.occ_symbol("QQQ", expiry, "put", k)] = ("p", k)
        q = tradier_orders.quotes(list(plan))
        row = build_row(spot, q, plan, datetime.now(timezone.utc).isoformat(timespec="seconds"))
        if row["c"] or row["p"]:
            with open(PATH, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(row) + "\n")
    except Exception:
        logger.debug("Ladder recorder skipped this cycle.", exc_info=True)
