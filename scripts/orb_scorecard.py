"""Forward scorecard for the ORB preview (orb_signals.jsonl). Rules are PRE-COMMITTED here, before any forward data.

Five columns, kept separate (D was pre-registered 2026-12-11 before any forward data, from a backtest search whose selection had
no predictive value; it is scored exactly like B and C): BASELINE (every signal), B (prior-day range < 10-day ATR), C (opening-range width
0.20-0.55 x ATR14), and B+C overlap (observational only; never a promotion candidate before PROMOTE_MIN_SESSIONS and
never on this scorecard's verdict). D is filter B + width-4 spreads + the 9-EMA cut exit.

Prices: every hypothetical trade is scored two ways from the real quotes the preview logged:
  ASSUMED  entry at mid + 0.01, exit at mid - 0.01 (the backtest's assumption)
  NATURAL  entry at the ask, exit at the bid (what crossing the spread costs; a floor for stop slippage)
Real stop slippage cannot be measured from a preview: it has no fills. It is audited from trades.jsonl once orders exist.
The INVERSE control (the opposite option at the same times) is reported beside each column; it is not part of the verdict
but a rule whose inverse earns as much has shown no directional edge.

PROMOTE to small live sizing only if, over >= PROMOTE_MIN_SESSIONS forward sessions, a column (B or C, never B+C):
  (a) NATURAL-fill expectancy > +PROMOTE_MIN_PER_DAY per session, and
  (b) it beats BASELINE's NATURAL-fill $/session on the same window.
KILL a column that is <= 0 per session on NATURAL fills after KILL_AFTER_SESSIONS sessions.

    python scripts/orb_scorecard.py [path/to/orb_signals.jsonl]
"""
from __future__ import annotations

import json
import os
import sys

PROMOTE_MIN_SESSIONS = 30
PROMOTE_MIN_PER_DAY = 3.00
KILL_AFTER_SESSIONS = 30
FEES = 0.0023
HALF_PX = 0.01


def load(path: str) -> list:
    with open(path, encoding="utf-8") as fh:
        return [json.loads(x) for x in fh if x.strip()]


def _px(book: dict, entering: bool, mode: str):
    if not book or book.get("mid") is None:
        return None
    if mode == "natural":
        v = book["ask"] if entering else book["bid"]
    else:
        v = book["mid"] + HALF_PX if entering else book["mid"] - HALF_PX
    return None if v is None else max(float(v), 0.0)


def trades(rows: list) -> list:
    """One dict per day: the signal, its entry books, and each exit leg with the books at that moment."""
    by: dict = {}
    for r in rows:
        d = by.setdefault(r["day"], {"day": r["day"], "exits": []})
        if r["kind"] == "signal":
            d["signal"] = r
        elif r["kind"] == "exit":
            d["exits"].append(r)
        elif r["kind"] == "exit_D":
            d.setdefault("exits_D", []).append(r)
    return [d for d in by.values() if d.get("signal") and (d["exits"] or d.get("exits_D"))]


def pnl(t: dict, mode: str, inverse: bool, variant: str = "base") -> "float | None":
    sig = t["signal"]
    call = sig["side"] == "CALL"
    leg_key = ("put" if call else "call") if inverse else ("call" if call else "put")
    bk, exits = ("books_w4", t.get("exits_D", [])) if variant == "D" else ("books", t["exits"])
    if not exits:
        return None
    entry = _px(sig.get(bk, {}).get(leg_key), True, mode)
    if entry is None:
        return None
    total = 0.0
    for e in exits:
        out = _px(e.get(bk, {}).get(leg_key), False, mode)
        if out is None:
            return None
        total += (out - entry - 2 * FEES) * 100 * float(e.get("leg", 1.0))
    return total


def column(name: str, ts: list, sessions: int, variant: str = "base") -> dict:
    out = {"name": name, "sessions": sessions, "trades": len(ts)}
    for mode in ("assumed", "natural"):
        for inv in (False, True):
            p = [x for x in (pnl(t, mode, inv, variant) for t in ts) if x is not None]
            out[(mode, inv)] = dict(n=len(p), total=sum(p), per_day=sum(p) / sessions if sessions else 0.0,
                                    win=(100 * sum(1 for x in p if x > 0) / len(p)) if p else 0.0,
                                    worst=min(p) if p else 0.0)
    return out


def verdict(col: dict, base: dict) -> str:
    if col["name"].startswith("B+C"):
        return "observational only"
    s, nat = col["sessions"], col[("natural", False)]
    if s < PROMOTE_MIN_SESSIONS:
        return f"too early ({s}/{PROMOTE_MIN_SESSIONS} sessions)"
    ok_a = nat["per_day"] > PROMOTE_MIN_PER_DAY
    ok_b = nat["per_day"] > base[("natural", False)]["per_day"]
    if ok_a and ok_b:
        return "PROMOTE to small live sizing"
    if nat["per_day"] <= 0 and s >= KILL_AFTER_SESSIONS:
        return "KILL"
    return f"HOLD (a: ${nat['per_day']:+.2f}/day vs +{PROMOTE_MIN_PER_DAY:.2f} {'ok' if ok_a else 'fail'}; vs baseline {'ok' if ok_b else 'fail'})"


def main(path: str) -> None:
    rows = load(path)
    sessions = len({r["day"] for r in rows if r["kind"] == "session"})
    ts = trades(rows)
    cols = [column("BASELINE", ts, sessions),
            column("B  prior range < 10D ATR", [t for t in ts if t["signal"].get("filter_B_prior_lt_atr10")], sessions),
            column("C  OR 0.20-0.55 x ATR14", [t for t in ts if t["signal"].get("filter_C_width")], sessions),
            column("D  B + w4 + EMA9 cut", [t for t in ts if t["signal"].get("filter_B_prior_lt_atr10")], sessions, "D"),
            column("B+C overlap", [t for t in ts if t["signal"].get("filter_B_prior_lt_atr10") and t["signal"].get("filter_C_width")], sessions)]
    print(f"{sessions} forward sessions logged, {len(ts)} completed hypothetical trades\n")
    for c in cols:
        print(f"{c['name']:26s} trades {c['trades']:3d}")
        for mode in ("assumed", "natural"):
            f, i = c[(mode, False)], c[(mode, True)]
            print(f"   {mode:8s} $/session {f['per_day']:+7.2f}  win {f['win']:3.0f}%  worst {f['worst']:+7.1f}   | inverse $/session {i['per_day']:+7.2f}")
        print(f"   verdict: {verdict(c, cols[0])}")
    print("\nStop slippage is NOT measurable here (no fills). Audit it from trades.jsonl once orders exist.")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "orb_signals.jsonl"))
