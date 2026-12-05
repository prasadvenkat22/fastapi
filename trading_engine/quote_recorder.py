"""Quote recorder: the real bid/ask of the spreads the engine would trade, once a cycle.

WHY. The replay prices spreads with a formula because nobody stored real option quotes, so its dollar
results cannot be checked (it ran ~$10 a trade too generous against live fills in the one week that
could be compared). This writes one JSON line per cycle to quotes.jsonl (bind-mounted at /app, beside
decisions.jsonl) with the call and the put spread at the strikes the engine would pick right now:
bid / ask / mid of the net spread, the spot, and the EMA signal. After a few weeks the replay can
price from these instead of the formula.

Nothing here changes a trading decision: one batched quote request, every failure swallowed, off with
TRADING_QUOTE_RECORDER=false.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

ENABLED = os.getenv("TRADING_QUOTE_RECORDER", "true").lower() == "true"
PATH = os.getenv("TRADING_QUOTES_PATH", os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "quotes.jsonl"))


def spread_quote(q: dict, long_sym: str, short_sym: str) -> "dict | None":
    """Net (long - short) bid / ask / mid from a quotes() answer, or None when a leg is unquoted."""
    try:
        lb, la = float(q[long_sym]["bid"]), float(q[long_sym]["ask"])
        sb, sa = float(q[short_sym]["bid"]), float(q[short_sym]["ask"])
    except (KeyError, TypeError, ValueError):
        return None
    if min(lb, la, sb, sa) < 0 or la < lb or sa < sb:
        return None
    bid, ask = lb - sa, la - sb
    return {"bid": round(bid, 3), "ask": round(ask, 3), "mid": round((bid + ask) / 2.0, 3),
            "legs": [round(lb, 2), round(la, 2), round(sb, 2), round(sa, 2)]}


def record(tb: "dict | None", now: "datetime | None" = None) -> None:
    """Append this cycle's call and put spread quotes. Never raises."""
    if not ENABLED or not tb or not tb.get("spot"):
        return
    try:
        from . import playbook as PB
        from . import tradier_orders
        from .broker import round_to_strike
        from .data_feed import today_expiry
        now = now or datetime.now(ZoneInfo("America/New_York"))
        window = PB.window_for(now)
        if window is None:
            return
        spot = float(tb["spot"])
        atm = round_to_strike(spot)
        expiry = today_expiry()
        spreads = {}
        symbols = []
        for bullish in (True, False):
            long_k, short_k = PB.strikes_for(window, atm, bullish, now)
            cp = "call" if bullish else "put"
            ls = tradier_orders.occ_symbol("QQQ", expiry, cp, long_k)
            ss = tradier_orders.occ_symbol("QQQ", expiry, cp, short_k)
            spreads[cp] = (long_k, short_k, ls, ss)
            symbols += [ls, ss]
        q = tradier_orders.quotes(symbols)
        row = {"t": datetime.now(timezone.utc).isoformat(timespec="seconds"), "spot": round(spot, 2),
               "signal": tb.get("ema_signal"), "width": round(abs(next(iter(spreads.values()))[0]
                                                                       - next(iter(spreads.values()))[1]), 2)}
        for cp, (lk, sk, ls, ss) in spreads.items():
            row[cp] = dict(long=lk, short=sk, **(spread_quote(q, ls, ss) or {"bid": None, "ask": None, "mid": None}))
        with open(PATH, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row) + "\n")
    except Exception:
        logger.debug("Quote recorder skipped this cycle.", exc_info=True)
