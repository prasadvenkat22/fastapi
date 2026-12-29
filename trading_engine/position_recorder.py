"""Position-path and booked-trade recorders: the real prices of the trades the engine actually holds.

WHY. quote_recorder.py stores the spread the engine WOULD pick; it says nothing about the spread it
HOLDS, and after 10-16 decisions.jsonl carries no booked prices at all. The replay therefore still
prices every held minute and every exit with a formula, so its dollars cannot be checked against live
fills. Two append-only JSON-lines files, bind-mounted at /app beside quotes.jsonl:

  positions.jsonl  one row per cycle while a position is open: spot, the real bid/ask/mid of the
                   held spread, the engine's mark, return and peak, minutes held.
  trades.jsonl     "open" row at the entry fill (decision price vs fill) and "close" row at booking
                   (reason, mark and bid at the decision, the actual fill, realised dollars).

Nothing here changes a trading decision: every function swallows its own errors and returns None.
Off with TRADING_POSITION_RECORDER=false.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

ENABLED = os.getenv("TRADING_POSITION_RECORDER", "true").lower() == "true"
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
POSITIONS_PATH = os.getenv("TRADING_POSITIONS_PATH", os.path.join(_ROOT, "positions.jsonl"))
TRADES_PATH = os.getenv("TRADING_TRADES_PATH", os.path.join(_ROOT, "trades.jsonl"))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _num(x, nd: int = 3):
    try:
        return None if x is None else round(float(x), nd)
    except (TypeError, ValueError):
        return None


def _book(q: "dict | None") -> dict:
    q = q or {}
    return {"bid": _num(q.get("bid")), "ask": _num(q.get("ask")), "mid": _num(q.get("mid"))}


def _held(row) -> dict:
    return {"strategy": getattr(row, "strategy", None), "playbook": getattr(row, "playbook", None),
            "long": getattr(row, "long_strike", None), "short": getattr(row, "short_strike", None),
            "qty": getattr(row, "quantity", None)}


def _minutes_held(row) -> "float | None":
    opened = getattr(row, "opened_at", None)
    if not isinstance(opened, datetime):
        return None
    if opened.tzinfo is None:
        opened = opened.replace(tzinfo=timezone.utc)
    return round((datetime.now(timezone.utc) - opened).total_seconds() / 60.0, 1)


def _append(path: str, row: dict) -> None:
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(row) + "\n")


def record_position(row, spot, market_quote, mark, return_pct, peak_pct) -> None:
    """One line per cycle while `row` (an OpenPosition) is open. Never raises."""
    if not ENABLED or row is None:
        return
    try:
        _append(POSITIONS_PATH, {
            "t": _now(), "spot": _num(spot, 2), **_held(row), "entry": _num(row.entry_net_debit),
            "quote": _book(market_quote), "mark": _num(mark), "return_pct": _num(return_pct, 2),
            "peak_pct": _num(peak_pct, 2), "held_min": _minutes_held(row)})
    except Exception:
        logger.debug("Position recorder skipped this cycle.", exc_info=True)


def record_open(position, decision_price, fill_price, filled: bool, quote: "dict | None" = None) -> None:
    """The entry: price the engine decided on against the fill it got. Never raises."""
    if not ENABLED or position is None:
        return
    try:
        _append(TRADES_PATH, {
            "t": _now(), "kind": "open", **_held(position), "decision_price": _num(decision_price),
            "fill_price": _num(fill_price), "filled": bool(filled),
            "slippage": None if (decision_price is None or fill_price is None)
            else _num(float(fill_price) - float(decision_price)), "quote": _book(quote)})
    except Exception:
        logger.debug("Trade recorder skipped an open.", exc_info=True)


def record_close(row, reason, mark, quote: "dict | None", fill_price, filled: bool,
                 return_pct, peak_pct, realized_dollars, rejected: bool = False, order_id=None) -> None:
    """The exit: what the rule saw (mark, bid) against what the broker paid. Never raises."""
    if not ENABLED or row is None:
        return
    try:
        bid = (quote or {}).get("bid")
        _append(TRADES_PATH, {
            "t": _now(), "kind": "close", **_held(row), "entry": _num(row.entry_net_debit),
            "reason": reason, "mark": _num(mark), "quote": _book(quote), "fill_price": _num(fill_price),
            "filled": bool(filled), "rejected": bool(rejected),
            "fill_vs_bid": None if (bid is None or fill_price is None) else _num(float(fill_price) - float(bid)),
            "fill_vs_mark": None if (mark is None or fill_price is None) else _num(float(fill_price) - float(mark)),
            "return_pct_at_decision": _num(return_pct, 2), "peak_pct": _num(peak_pct, 2),
            "realized_dollars": _num(realized_dollars, 2), "held_min": _minutes_held(row),
            **({"order_id": order_id} if order_id and not filled else {})})
    except Exception:
        logger.debug("Trade recorder skipped a close.", exc_info=True)


def settle_closes(order_status, day: "str | None" = None) -> int:
    """Today's closes booked before the broker confirmed them: ask again and record the real fill.

    A sale that fills after the few seconds the close path waits was left filled=false
    at the limit price, so it did not count toward the next trade (2026-12-28: filled
    at 1.01, booked unfilled at 0.97). order_status(order_id) is the broker read.
    Returns how many rows were corrected. Never raises.
    """
    day = day or _now()[:10]
    try:
        with open(TRADES_PATH, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
        fixed = 0
        for i, line in enumerate(lines):
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if (r.get("kind") != "close" or r.get("filled") or r.get("rejected") or not r.get("order_id")
                    or not str(r.get("t", "")).startswith(day)):
                continue
            try:
                order = order_status(r["order_id"])
                price = abs(float(order.get("avg_fill_price") or 0))
            except Exception:
                logger.warning("Could not re-read order %s.", r["order_id"], exc_info=True)
                continue
            if str(order.get("status", "")).lower() != "filled" or price <= 0:
                continue
            sign = -1 if "CREDIT" in str(r.get("strategy", "")) else 1
            r.update(filled=True, fill_price=_num(price),
                     realized_dollars=_num(sign * (price - float(r["entry"])) * float(r["qty"]) * 100, 2))
            bid = (r.get("quote") or {}).get("bid")
            r["fill_vs_bid"] = None if bid is None else _num(price - float(bid))
            r["fill_vs_mark"] = None if r.get("mark") is None else _num(price - float(r["mark"]))
            lines[i] = json.dumps(r)
            fixed += 1
            logger.info("Close order %s confirmed filled at %.2f — trade log corrected.", r["order_id"], price)
        if fixed:
            with open(TRADES_PATH + ".tmp", "w", encoding="utf-8") as fh:
                fh.write("\n".join(lines) + "\n")
            os.replace(TRADES_PATH + ".tmp", TRADES_PATH)
        return fixed
    except FileNotFoundError:
        return 0
    except Exception:
        logger.exception("Could not settle unconfirmed closes.")
        return 0
