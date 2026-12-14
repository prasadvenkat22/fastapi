"""Score the band-touch exit grid from bandtouch_shadow.jsonl. Read-only.

    python scripts/bandtouch_scorecard.py [path]

One row per (take-profit, stop) pair: the same real trades, exited by that rule at the real bid. $ per contract (per_share x 100).
~20 pairs on the same trades, so only a clear margin over the engine's current pair (tp25 / sl35) at 30+ trades means anything.
"""
from __future__ import annotations

import json
import math
import os
import sys
from collections import defaultdict

PATH = sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bandtouch_shadow.jsonl")


def load(path: str) -> list:
    try:
        with open(path, encoding="utf-8") as fh:
            return [json.loads(x) for x in fh if x.strip()]
    except OSError:
        return []


def score(rows: list) -> dict:
    by = defaultdict(list)
    for r in rows:
        if r.get("kind") == "exit":
            by[r["variant"]].append(float(r["per_share"]) * 100.0)
    out = {}
    for name, v in by.items():
        n = len(v)
        mean = sum(v) / n
        sd = math.sqrt(sum((x - mean) ** 2 for x in v) / (n - 1)) if n > 1 else 0.0
        out[name] = {"n": n, "mean": mean, "sum": sum(v), "win": 100.0 * sum(x > 0 for x in v) / n, "worst": min(v),
                     "t": mean / (sd / math.sqrt(n)) if sd > 0 else 0.0}
    return out


def main() -> None:
    rows = load(PATH)
    opened = sum(1 for r in rows if r.get("kind") == "open")
    res = score(rows)
    print(f"{opened} shadow trades logged; engine's current pair is tp25/sl35 (live rule: TP ~+25%, stop -35%)")
    if not res:
        print("no completed variants yet")
        return
    print(f"{'variant':12s}{'n':>4s}{'$/trade':>9s}{'sum':>8s}{'win%':>6s}{'worst':>7s}{'t':>6s}")
    for name, s in sorted(res.items(), key=lambda kv: -kv[1]["mean"]):
        print(f"{name:12s}{s['n']:4d}{s['mean']:+9.1f}{s['sum']:+8.0f}{s['win']:6.0f}{s['worst']:+7.0f}{s['t']:+6.1f}")


if __name__ == "__main__":
    main()
