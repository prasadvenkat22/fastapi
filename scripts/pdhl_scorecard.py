"""Forward scorecard for the prior-day high/low breakout preview (pdhl_signals.jsonl). PRE-COMMITTED 2026-12-11.

Per signal both sides are tracked from the same bar: CHOSEN (the breakout direction), OTHER (the inverse) and CONTROL (their
average, a random side). Every price is the real quote the preview logged: entry at the ask, exit at the bid (or mid-0.01
for the take profit). A session with no signal counts as $0 in the per-session figures.

PROMOTE to small live sizing only if, over >= 30 sessions, CHOSEN beats +$3.00 per session AND beats CONTROL by a positive
margin. KILL if CHOSEN is <= 0 per session after 30 sessions. Anything else: keep collecting. Real stop slippage is audited
from trades.jsonl once orders exist; a preview has no fills.

    python scripts/pdhl_scorecard.py [path/to/pdhl_signals.jsonl]
"""
from __future__ import annotations

import json
import os
import sys

MIN_SESSIONS, MIN_PER_DAY, FEES = 30, 3.00, 0.0023


def load(path: str) -> list:
    with open(path, encoding="utf-8") as fh:
        return [json.loads(x) for x in fh if x.strip()]


def score(rows: list) -> dict:
    sessions = {r["day"] for r in rows if r.get("kind") == "session"}
    by_day: dict = {}
    for r in rows:
        if r.get("kind") == "exit" and r.get("entry"):
            pnl = r["per_share"] * 100 - FEES * 200
            d = by_day.setdefault(r["day"], {"chosen": None, "other": None})
            d["chosen" if r.get("chosen") else "other"] = pnl
    n = max(len(sessions), len(by_day))
    done = [d for d in by_day.values() if d["chosen"] is not None and d["other"] is not None]
    ch = sum(d["chosen"] for d in done)
    ot = sum(d["other"] for d in done)
    return {"sessions": n, "signals": len(done), "chosen_per_session": ch / n if n else 0.0,
            "other_per_session": ot / n if n else 0.0, "control_per_session": (ch + ot) / 2 / n if n else 0.0,
            "wins": sum(1 for d in done if d["chosen"] > 0)}


def alt_rows(rows: list, name: str) -> list:
    """The alt_exit rows of one alternative exit (A18 stop-only to 15:45, A17 scale + EMA9 trail) shaped like exit rows."""
    return [{**r, "kind": "exit"} for r in rows if r.get("kind") == "alt_exit" and r.get("alt") == name]


def split_inside(rows: list) -> dict:
    """INFORMATION ONLY (the verdict ignores it): chosen and inverse $/trade on signals tagged inside_day True vs False."""
    out = {True: {"chosen": [], "other": []}, False: {"chosen": [], "other": []}}
    for r in rows:
        if r.get("kind") == "exit" and r.get("entry") and r.get("inside_day") is not None:
            out[bool(r["inside_day"])]["chosen" if r.get("chosen") else "other"].append(r["per_share"] * 100 - FEES * 200)
    return {("inside" if k else "other days"): {"n": len(v["chosen"]),
            "chosen": sum(v["chosen"]) / len(v["chosen"]) if v["chosen"] else None,
            "inverse": sum(v["other"]) / len(v["other"]) if v["other"] else None} for k, v in out.items()}


def verdict(s: dict) -> str:
    if s["sessions"] < MIN_SESSIONS:
        return f"KEEP COLLECTING ({s['sessions']}/{MIN_SESSIONS} sessions)"
    if s["chosen_per_session"] <= 0:
        return "KILL (<= 0 per session on real quotes)"
    if s["chosen_per_session"] > MIN_PER_DAY and s["chosen_per_session"] > s["control_per_session"]:
        return "PROMOTE to small live sizing (rules met)"
    return "KEEP COLLECTING (positive but below the bar)"


def main() -> None:
    path = sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "pdhl_signals.jsonl")
    s = score(load(path))
    print(f"sessions {s['sessions']}  signals with both sides closed {s['signals']}  chosen wins {s['wins']}")
    print(f"per session: chosen {s['chosen_per_session']:+.2f}  other (inverse) {s['other_per_session']:+.2f}  "
          f"control {s['control_per_session']:+.2f}")
    print(verdict(s))
    rows = load(path)
    sess = [r for r in rows if r.get("kind") == "session"]
    for nm, label in (("A18", "stop-only to 15:45"), ("A17", "scale half + EMA9 trail")):
        a = score(sess + alt_rows(rows, nm))
        print(f"  alt exit {nm} ({label}): signals {a['signals']}  per session chosen {a['chosen_per_session']:+.2f}  "
              f"inverse {a['other_per_session']:+.2f}  control {a['control_per_session']:+.2f}  (information; the verdict above is the -35/+40 exit)")
    for k, v in split_inside(rows).items():
        if v["n"]:
            print(f"  {k:10s} n={v['n']:3d}  chosen {v['chosen']:+.2f}/trade  inverse {v['inverse']:+.2f}/trade  (tag only, not in the verdict)")


if __name__ == "__main__":
    main()
